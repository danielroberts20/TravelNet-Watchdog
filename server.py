"""
Minimal HTTP server exposing watchdog status endpoints.
Runs in a background thread alongside the main monitoring loop.
"""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import json
import logging
import os
import threading
import time
from log_mirror import MIRROR_LOG_DIR, MIRROR_CONTAINERS
from logtools import tail_bytes, tail_lines
import actions as _actions
import recovery_state
from notify import notify as _notify
from config import CONTROL_BIND_HOST, MAINTENANCE_PATH, WATCHDOG_ADMIN_TOKEN
import approvals
import coordinator

logger = logging.getLogger(__name__)

import socket as _socket
import json as _json

PICO_IP       = "192.168.0.73"
PICO_UDP_PORT = 9002

PORT = 9001
MAX_CONCURRENT_REQUESTS = 8          # beyond this the server answers 503 at once instead of starting more threads
MIRROR_RESPONSE_MAX_BYTES = 1024 * 1024
# Manual requests only (the automatic recovery in watchdog.py calls the actions directly and has its own cap).
ACTION_COOLDOWN_S = {"power-cycle": 600, "reboot-travelnet": 600}
MAINTENANCE_MAX_SECONDS = 600
_LOG_PATH = "/home/dan/watchdog/watchdog.log"


def _push_to_pico(step: str, text: str, msg_type: str = "watchdog") -> None:
    """Fire-and-forget UDP push to the Pico display. Never raises."""
    try:
        payload = _json.dumps({"type": msg_type, "step": step, "text": text}).encode()
        sock = _socket.socket(_socket.AF_INET, _socket.SOCK_DGRAM)
        sock.sendto(payload, (PICO_IP, PICO_UDP_PORT))
        sock.close()
    except Exception as e:
        logger.warning(f"Pico push failed (non-fatal): {e}")


def _push_maintenance_to_pico(active: bool) -> None:
    """Fire-and-forget UDP push to notify the Pico of maintenance mode changes."""
    try:
        payload = _json.dumps({"type": "maintenance", "active": active}).encode()
        sock = _socket.socket(_socket.AF_INET, _socket.SOCK_DGRAM)
        sock.sendto(payload, (PICO_IP, PICO_UDP_PORT))
        sock.close()
    except Exception as e:
        logger.warning(f"Pico maintenance push failed (non-fatal): {e}")


# Shared state
_maintenance_until: float = 0.0
_maintenance_forced: bool = False
_lock = threading.Lock()
_last_started: dict[str, float] = {}     # action name -> when a manual request last started it

_state: dict = {
    "consecutive_failures": 0,
    "shelly_failures": 0,
    "cloudflare_failures": 0,
    "prefect_failures": 0,
    "last_recovery_at": 0.0,
    "internet_ok": None,
    "lan_ok": None,
    "tailscale_ok": None,
    "api_ok": None,
    "shelly_ok": None,
    "cloudflare_ok": None,
    "prefect_ok": None,
    "ssh_tailscale_ok": None,
    "ssh_lan_ok": None,
    "last_check_at": None,
    "internet_detail": "",
    "lan_detail": "",
    "tailscale_detail": "",
    "api_detail": "",
    "shelly_detail": "",
    "cloudflare_detail": "",
    "prefect_detail": "",
    "ssh_detail": "",
    "certs": [],
}
_last_action: dict = {
    "name": None,
    "started_at": None,
    "finished_at": None,
    "success": None,
    "detail": None,
    "running": False,
}


def _save_maintenance() -> None:
    """Persist maintenance mode so a Watchdog restart or reboot does not silently end it."""
    try:
        recovery_state.save_state(MAINTENANCE_PATH, {"until": _maintenance_until, "forced": _maintenance_forced})
    except Exception as e:
        logger.warning("Could not persist maintenance mode: %s", e)


def load_maintenance(now: float | None = None) -> None:
    """Restore maintenance mode saved by a previous run. An end time further away than the maximum window means
    the clock was wrong when it was saved (no RTC), so it is clamped."""
    global _maintenance_until, _maintenance_forced
    now = time.time() if now is None else now
    saved = recovery_state.load_state(MAINTENANCE_PATH)
    until, forced = saved.get("until"), saved.get("forced")
    if isinstance(until, (int, float)) and not isinstance(until, bool) and until > now:
        with _lock:
            _maintenance_until = min(float(until), now + MAINTENANCE_MAX_SECONDS)
            _maintenance_forced = bool(forced) if isinstance(forced, bool) else False


def is_maintenance_mode() -> bool:
    with _lock:
        return time.time() < _maintenance_until

def set_maintenance_mode(forced: bool = False):
    global _maintenance_until, _maintenance_forced
    with _lock:
        _maintenance_until = time.time() + MAINTENANCE_MAX_SECONDS
        _maintenance_forced = forced
    _save_maintenance()
    _push_maintenance_to_pico(True)

def is_maintenance_forced() -> bool:
    with _lock:
        return _maintenance_forced and time.time() < _maintenance_until

def clear_maintenance_mode():
    global _maintenance_until, _maintenance_forced
    with _lock:
        _maintenance_until = 0.0
        _maintenance_forced = False
    _save_maintenance()
    _push_maintenance_to_pico(False)

def last_manual_action() -> dict:
    """A copy of the most recent manual action (name, started_at, ...), for the incident history."""
    with _lock:
        return dict(_last_action)


def update_watchdog_state(**kwargs):
    with _lock:
        _state.update(kwargs)

def _get_status_snapshot() -> dict:
    with _lock:
        s = dict(_state)
        la = dict(_last_action)
        now = time.time()
        maint_active = now < _maintenance_until
        maint_until_val = _maintenance_until if maint_active else None
        maint_forced = _maintenance_forced and maint_active
    s["maintenance_mode"] = maint_active
    s["maintenance_until"] = maint_until_val
    s["maintenance_forced"] = maint_forced
    s["last_action"] = la
    return s


def get_last_wol() -> str:
    try:
        with open("/tmp/last_wol_sent", "r") as f:
            return f.read().strip()
    except FileNotFoundError:
        return "1970-01-01T00:00:00+00:00"


def _run_action(name: str, fn):
    with _lock:
        _last_action.update({
            "name": name,
            "started_at": time.time(),
            "finished_at": None,
            "success": None,
            "detail": None,
            "running": True,
        })
    logger.info("Manual action started: %s", name)
    _notify("🛠️ Watchdog", f"Manual action started: {name}")
    entry = None
    if name in _COORD_ACTION:
        try:
            entry = coordinator.COORD.begin("manual", _COORD_ACTION[name], "", time.time())
        except Exception as e:
            logger.warning("Coordinator error: %s", type(e).__name__)
    try:
        ok, detail = fn()
    except Exception as e:
        ok, detail = False, str(e)
    if entry is not None:
        try:
            coordinator.COORD.end(entry, ok, time.time())
        except Exception as e:
            logger.warning("Coordinator error: %s", type(e).__name__)
    with _lock:
        _last_action.update({
            "finished_at": time.time(),
            "success": ok,
            "detail": detail,
            "running": False,
        })
    logger.info("Manual action finished: %s ok=%s", name, ok)
    _notify("🛠️ Watchdog", f"Manual action {name} {'succeeded' if ok else 'FAILED'}: {str(detail)[:200]}")


# The manual buttons that change the main Pi, as the coordinator names them (wake/shutdown of the GPU PC are not coordinated).
_COORD_ACTION = {"restart-docker": coordinator.RESTART_STACK, "rebuild-docker": coordinator.RESTART_STACK,
                 "reboot-travelnet": coordinator.REBOOT, "power-cycle": coordinator.POWER_CYCLE}

_ACTION_MAP = {
    "restart-docker":  ("restart-docker",  _actions.ssh_restart_docker),
    "rebuild-docker":  ("rebuild-docker",  _actions.ssh_rebuild_docker),
    "reboot-travelnet":("reboot-travelnet",_actions.ssh_reboot_travelnet),
    "power-cycle":     ("power-cycle",     _actions.shelly_power_cycle),
    "wake-pc":         ("wake-pc",         _actions.wake_pc),
    "shutdown-pc":     ("shutdown-pc",     _actions.shutdown_pc),
}


_DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Watchdog</title>
<style>
*{box-sizing:border-box;margin:0;padding:0}
body{background:#0f0f0f;color:#e0e0e0;font-family:'Courier New',Courier,monospace;font-size:14px;padding:16px;max-width:900px;margin:0 auto}
h1{color:#e0e0e0;font-size:18px;margin-bottom:16px;letter-spacing:2px}
.section{background:#1e1e1e;border-radius:4px;padding:16px;margin-bottom:14px}
.section h2{font-size:11px;text-transform:uppercase;color:#555;margin-bottom:12px;letter-spacing:2px}
.ok{color:#00ff88}
.fail{color:#ff4444}
.warn{color:#ffaa00}
.muted{color:#555}
.checks{display:flex;flex-wrap:wrap;gap:16px;align-items:center;margin-top:12px}
.checks-summary{cursor:pointer;display:flex;align-items:center;gap:8px;font-size:13px;user-select:none}
.checks-summary .pill{width:9px;height:9px;border-radius:50%;background:currentColor}
.checks-summary .chev{font-size:10px;color:#555;transition:transform .15s;margin-left:2px}
.checks-summary.expanded .chev{transform:rotate(90deg)}
.check{display:flex;align-items:baseline;gap:6px}
.check .sym{font-size:16px}
.check .lbl{color:#888;font-size:12px}
.check .det{color:#555;font-size:11px}
.meta-row{margin-top:10px;font-size:11px;color:#555}
button{font-family:inherit;font-size:12px;padding:7px 12px;border:1px solid #333;border-radius:4px;cursor:pointer;background:#252525;color:#e0e0e0}
button:hover:not(:disabled){background:#303030}
button:disabled{opacity:0.35;cursor:not-allowed}
button.armed{color:#ffaa00;border-color:#ffaa00}
.maint-status{font-size:14px;margin-bottom:10px;min-height:20px}
.maint-btns{display:flex;gap:8px;flex-wrap:wrap}
.act-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:8px}
.last-act .name{font-size:14px}
.last-act .ts{font-size:11px;color:#555;margin-top:4px}
.last-act .det{font-size:11px;color:#888;margin-top:4px;word-break:break-all}
.log-ctrl{display:flex;align-items:center;gap:14px;flex-wrap:wrap;margin-bottom:8px}
.log-ctrl label{font-size:12px;color:#888}
.log-ctrl select{font-family:inherit;font-size:12px;background:#252525;color:#e0e0e0;border:1px solid #333;border-radius:4px;padding:4px 6px}
.log-ctrl input[type=checkbox]{margin-right:4px}
pre{font-family:'Courier New',Courier,monospace;font-size:11px;line-height:1.5;background:#0a0a0a;padding:12px;border-radius:4px;max-height:420px;overflow-y:auto;white-space:pre-wrap;word-break:break-all}
.le{color:#ff4444}
.lw{color:#ffaa00}
@media(max-width:480px){.act-grid{grid-template-columns:1fr 1fr}.checks{gap:10px}}
</style>
</head>
<body>
<h1>WATCHDOG</h1>

<div class="section">
  <h2>Checks</h2>
  <div class="checks-summary" id="checks-summary" onclick="toggleChecksExpanded()">
    <span class="muted">Loading...</span>
  </div>
  <div class="checks" id="checks" style="display:none"></div>
  <div class="meta-row" id="meta-row"></div>
</div>

<div class="section" id="certs-section" style="display:none">
  <h2>TLS Certs</h2>
  <div id="certs-list"></div>
</div>

<div class="section">
  <h2>Maintenance Mode</h2>
  <div class="maint-status" id="maint-status"><span class="muted">Loading...</span></div>
  <div class="maint-btns">
    <button id="btn-maint-enable" onclick="toggleMaintenance()" style="display:none">Enable</button>
    <button id="btn-maint-force" onclick="forceMaintenance()" style="display:none">Force Enable</button>
    <button id="btn-maint-clear" onclick="clearMaintenance()" style="display:none">Clear</button>
  </div>
</div>

<div class="section">
  <h2>Last Manual Action</h2>
  <div class="last-act" id="last-act"><span class="muted">None</span></div>
</div>

<div class="section">
  <h2>Actions</h2>
  <div class="act-grid">
    <button onclick="triggerAction('restart-docker',this)">Restart Docker</button>
    <button onclick="triggerAction('rebuild-docker',this)">Rebuild Docker</button>
    <button onclick="triggerAction('reboot-travelnet',this)">Reboot Pi</button>
    <button onclick="triggerAction('power-cycle',this)">Power Cycle</button>
    <button onclick="triggerAction('wake-pc',this)">Wake PC</button>
    <button onclick="triggerAction('shutdown-pc',this)">Shutdown PC</button>
  </div>
</div>

<div class="section">
  <h2>Logs</h2>
  <div class="log-ctrl">
    <label>Lines:
      <select id="log-n" onchange="fetchLogs()">
        <option value="50">50</option>
        <option value="100" selected>100</option>
        <option value="200">200</option>
        <option value="500">500</option>
      </select>
    </label>
    <label><input type="checkbox" id="log-auto" onchange="toggleLogAuto()"> Auto-refresh (10s)</label>
    <button onclick="fetchLogs()" style="padding:4px 10px">Refresh</button>
  </div>
  <pre id="log-pre"><span class="muted">Loading...</span></pre>
</div>

<script>
var _confirmTimers = {};
var _logTimer = null;
var _cntdwnTimer = null;
var _cntdwnUntil = null;
var _checksExpanded = false;

function toggleChecksExpanded(){
  _checksExpanded = !_checksExpanded;
  document.getElementById('checks').style.display = _checksExpanded ? 'flex' : 'none';
  document.getElementById('checks-summary').classList.toggle('expanded', _checksExpanded);
}

function wdToken(){ return sessionStorage.getItem('wdToken') || ''; }
function api(url, opts, interactive){
  opts = opts || {};
  var t = wdToken();
  if(!t && interactive){
    t = (window.prompt('Control token') || '').trim();
    if(t){ sessionStorage.setItem('wdToken', t); }
  }
  if(!t){ return Promise.reject(new Error('no token')); }
  opts.headers = Object.assign({}, opts.headers, {'Authorization': 'Bearer ' + t});
  return fetch(url, opts).then(function(r){
    if(r.status === 401){ sessionStorage.removeItem('wdToken'); }
    return r;
  });
}

function esc(s){
  return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
}

function statusRefresh(){
  fetch('/status').then(function(r){return r.json();}).then(function(d){
    renderChecks(d);
    renderCerts(d);
    renderMaintenance(d);
    renderLastAction(d);
    renderActionButtons(d);
  }).catch(function(){});
}

function renderChecks(d){
  var checks = [
    {label:'Internet',        ok:d.internet_ok,      det:d.internet_detail||''},
    {label:'LAN',             ok:d.lan_ok,           det:d.lan_detail||''},
    {label:'Tailscale',       ok:d.tailscale_ok,     det:d.tailscale_detail||''},
    {label:'API',             ok:d.api_ok,           det:d.api_detail||''},
    {label:'Shelly',          ok:d.shelly_ok,        det:d.shelly_detail||''},
    {label:'Cloudflare',      ok:d.cloudflare_ok,    det:d.cloudflare_detail||''},
    {label:'Prefect',         ok:d.prefect_ok,       det:d.prefect_failures>0?d.prefect_failures+' failures':''},
    {label:'SSH (Tailscale)', ok:d.ssh_tailscale_ok, det:d.ssh_detail||''},
    {label:'SSH (LAN)',       ok:d.ssh_lan_ok,       det:d.ssh_detail||''},
  ];
  var html = '';
  var healthy = 0, failed = 0;
  for(var i=0;i<checks.length;i++){
    var c = checks[i];
    var sym,cls;
    if(c.ok===true){sym='&#10003;';cls='ok';healthy++;}
    else if(c.ok===false){sym='&#10007;';cls='fail';failed++;}
    else{sym='?';cls='muted';}
    html += '<div class="check"><span class="sym '+cls+'">'+sym+'</span>'
          + '<span class="lbl">'+c.label+'</span>';
    if(c.det) html += '<span class="det">'+esc(c.det)+'</span>';
    html += '</div>';
  }
  document.getElementById('checks').innerHTML = html;

  var total = healthy + failed;
  var sumCls = total===0 ? 'muted' : (failed>0 ? 'fail' : 'ok');
  var sumText = total===0 ? 'No data yet' : (healthy+'/'+total+' healthy');
  document.getElementById('checks-summary').className = 'checks-summary' + (_checksExpanded?' expanded':'');
  document.getElementById('checks-summary').innerHTML =
    '<span class="pill '+sumCls+'"></span>'
    + '<span class="'+sumCls+'">'+sumText+'</span>'
    + '<span class="chev">&#9656;</span>';

  var cf = d.consecutive_failures||0;
  var lc = d.last_check_at ? new Date(d.last_check_at).toLocaleTimeString() : '—';
  document.getElementById('meta-row').textContent =
    'Consecutive failures: '+cf+' | Last check: '+lc;
}

function renderCerts(d){
  var certs = d.certs || [];
  var sec = document.getElementById('certs-section');
  if(!sec) return;
  if(certs.length===0){sec.style.display='none';return;}
  sec.style.display='';
  var clsMap = {ok:'ok',warn:'warn',critical:'fail',expired:'fail',missing:'muted',error:'muted'};
  var symMap = {ok:'&#10003;',warn:'!',critical:'&#10007;',expired:'&#10007;',missing:'?',error:'?'};
  var html = '<div class="checks">';
  for(var i=0;i<certs.length;i++){
    var c = certs[i];
    var cls = clsMap[c.status]||'muted';
    var sym = symMap[c.status]||'?';
    var det = c.days_remaining!=null
      ? c.days_remaining+'d (expires '+esc(c.expiry_date||'')+')'
      : esc(c.status);
    html += '<div class="check">'
      +'<span class="sym '+cls+'">'+sym+'</span>'
      +'<span class="lbl">'+esc(c.name)+'</span>'
      +'<span class="det">'+det+'</span>'
      +'</div>';
  }
  html += '</div>';
  document.getElementById('certs-list').innerHTML = html;
}

function renderMaintenance(d){
  var active = d.maintenance_mode;
  var until  = d.maintenance_until;
  var forced = d.maintenance_forced;
  var status  = document.getElementById('maint-status');
  var btnEn   = document.getElementById('btn-maint-enable');
  var btnFo   = document.getElementById('btn-maint-force');
  var btnCl   = document.getElementById('btn-maint-clear');
  if(active){
    var secs = Math.max(0,Math.round(until - Date.now()/1000));
    status.innerHTML = '<span class="warn">ACTIVE</span>'+(forced?' <span class="muted">(forced)</span>':'')+
      ' — expires in <span id="cntdwn">'+secs+'</span>s';
    btnEn.style.display='none';
    btnFo.style.display='none';
    btnCl.style.display='';
    startCountdown(until);
  } else {
    status.innerHTML = '<span class="muted">Inactive</span>';
    btnEn.style.display='';
    btnFo.style.display='';
    btnCl.style.display='none';
    stopCountdown();
  }
}

function startCountdown(until){
  _cntdwnUntil = until;
  if(_cntdwnTimer) return;
  _cntdwnTimer = setInterval(function(){
    var el = document.getElementById('cntdwn');
    if(!el){stopCountdown();return;}
    var secs = Math.max(0,Math.round(_cntdwnUntil - Date.now()/1000));
    el.textContent = secs;
    if(secs<=0) stopCountdown();
  },1000);
}
function stopCountdown(){
  if(_cntdwnTimer){clearInterval(_cntdwnTimer);_cntdwnTimer=null;}
  _cntdwnUntil=null;
}

function renderLastAction(d){
  var la = d.last_action;
  var el = document.getElementById('last-act');
  if(!la||!la.name){el.innerHTML='<span class="muted">None</span>';return;}
  var started = la.started_at ? new Date(la.started_at*1000).toLocaleTimeString() : '—';
  var finished = la.finished_at ? new Date(la.finished_at*1000).toLocaleTimeString() : '—';
  var stHtml;
  if(la.running) stHtml='<span class="warn">Running…</span>';
  else if(la.success===true) stHtml='<span class="ok">&#10003; Success</span>';
  else if(la.success===false) stHtml='<span class="fail">&#10007; Failed</span>';
  else stHtml='<span class="muted">—</span>';
  el.innerHTML = '<div class="name">'+esc(la.name)+' '+stHtml+'</div>'
    +'<div class="ts">Started: '+started+(la.running?'':' | Finished: '+finished)+'</div>'
    +(la.detail?'<div class="det">'+esc(la.detail)+'</div>':'');
}

function renderActionButtons(d){
  var running = d.last_action && d.last_action.running;
  document.querySelectorAll('.act-grid button').forEach(function(b){
    if(!b._armed) b.disabled = running;
  });
}

function triggerAction(action,btn){
  if(_confirmTimers[action]){
    clearTimeout(_confirmTimers[action]);
    delete _confirmTimers[action];
    btn.textContent = btn._orig;
    btn.classList.remove('armed');
    btn._armed = false;
    api('/action/'+action+'?confirm=yes',{method:'POST'},true)
      .then(function(r){return r.json();})
      .then(function(){setTimeout(statusRefresh,600);})
      .catch(function(){});
  } else {
    btn._orig = btn.textContent;
    btn.textContent = 'Confirm? ('+btn._orig+')';
    btn.classList.add('armed');
    btn._armed = true;
    _confirmTimers[action] = setTimeout(function(){
      btn.textContent = btn._orig;
      btn.classList.remove('armed');
      btn._armed = false;
      delete _confirmTimers[action];
    },5000);
  }
}

function toggleMaintenance(){
  api('/maintenance',{method:'POST'},true).then(statusRefresh).catch(function(){});
}
function forceMaintenance(){
  api('/maintenance?force=1',{method:'POST'},true).then(statusRefresh).catch(function(){});
}
function clearMaintenance(){
  api('/maintenance',{method:'DELETE'},true).then(statusRefresh).catch(function(){});
}

function fetchLogs(auto){
  var n = document.getElementById('log-n').value;
  api('/logs?n='+n, {}, auto !== false).then(function(r){return r.json();}).then(function(d){
    var pre = document.getElementById('log-pre');
    if(!d.lines||d.lines.length===0){pre.innerHTML='<span class="muted">No log lines.</span>';return;}
    pre.innerHTML = d.lines.map(function(line){
      var e = esc(line);
      if(/ERROR/.test(line)) return '<span class="le">'+e+'</span>';
      if(/WARNING/.test(line)) return '<span class="lw">'+e+'</span>';
      return e;
    }).join('\\n');
    pre.scrollTop = pre.scrollHeight;
  }).catch(function(){});
}

function toggleLogAuto(){
  if(document.getElementById('log-auto').checked){
    _logTimer = setInterval(function(){fetchLogs(false);},10000);
  } else {
    if(_logTimer){clearInterval(_logTimer);_logTimer=null;}
  }
}

statusRefresh();
setInterval(statusRefresh,15000);
fetchLogs(false);
</script>
</body>
</html>"""


class Handler(BaseHTTPRequestHandler):
    # Without this, a single stalled/slow client blocks the request-reading
    # step forever; combined with a single-threaded server that wedges every
    # later connection behind it until the OS backlog fills and everyone times out.
    timeout = 10

    def _require_token(self) -> bool:
        """True if the request carries the control token. Otherwise sends 401 (or 503 when no token is configured:
        the protected routes are refused, never left open) and returns False."""
        expected = WATCHDOG_ADMIN_TOKEN
        if not expected:
            self._json_response(503, {"error": "Control token is not configured on the Watchdog"})
            return False
        header = self.headers.get("Authorization", "")
        given = header[len("Bearer "):] if header.startswith("Bearer ") else ""
        if not hmac.compare_digest(given.encode("utf-8"), expected.encode("utf-8")):
            self._json_response(401, {"error": "Unauthorised"})
            return False
        return True

    def _json_response(self, code: int, data: dict):
        body = json.dumps(data).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        from urllib.parse import urlparse, parse_qs
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)

        if path == "/":
            body = _DASHBOARD_HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        elif path == "/compute/last-wol":
            self._json_response(200, {"timestamp": get_last_wol()})

        elif path == "/heartbeat":
            self._json_response(200, {"status": "ok", "maintenance": str(is_maintenance_mode())})

        elif path == "/status":
            try:
                snap = _get_status_snapshot()
                snap["checks"] = {
                    "internet":   {"ok": snap.get("internet_ok"),    "detail": snap.get("internet_detail", "")},
                    "lan":        {"ok": snap.get("lan_ok"),          "detail": snap.get("lan_detail", "")},
                    "tailscale":  {"ok": snap.get("tailscale_ok"),   "detail": snap.get("tailscale_detail", "")},
                    "api":        {"ok": snap.get("api_ok"),          "detail": snap.get("api_detail", "")},
                    "shelly":     {"ok": snap.get("shelly_ok"),       "detail": snap.get("shelly_detail", "")},
                    "cloudflare": {"ok": snap.get("cloudflare_ok"),  "detail": snap.get("cloudflare_detail", "")},
                    "prefect":    {"ok": snap.get("prefect_ok"),      "detail": snap.get("prefect_detail", "")},
                    "ssh_tailscale": {"ok": snap.get("ssh_tailscale_ok"), "detail": snap.get("ssh_detail", "")},
                    "ssh_lan":    {"ok": snap.get("ssh_lan_ok"),      "detail": snap.get("ssh_detail", "")},
                }
                snap["timestamp"] = snap.get("last_check_at")
                self._json_response(200, snap)
            except Exception as e:
                self._json_response(500, {"error": str(e)})

        elif path == "/logs" or path.startswith("/logs/"):
            if not self._require_token():
                return
            self._get_logs(path, query)

        else:
            self.send_response(404)
            self.end_headers()

    def _get_logs(self, path, query):
        if path == "/logs":
            try:
                n = int(query.get("n", ["100"])[0])
                n = max(1, min(n, 500))
                if not os.path.exists(_LOG_PATH):
                    self._json_response(200, {"lines": [], "file": _LOG_PATH, "error": "Log file not found"})
                    return
                self._json_response(200, {"lines": tail_lines(_LOG_PATH, n), "file": _LOG_PATH})
            except Exception as e:
                self._json_response(500, {"error": str(e), "lines": []})

        else:
            container = path[len("/logs/"):]

            if container == "watchdog":
                try:
                    lines = int(query.get("lines", ["200"])[0])
                    lines = max(1, min(lines, 1000))
                    if not os.path.exists(_LOG_PATH):
                        self._json_response(200, {"lines": [], "total_lines": 0, "file": "watchdog.log", "error": "Log file not found"})
                        return
                    self._json_response(200, {"lines": tail_lines(_LOG_PATH, lines), "file": "watchdog.log"})
                except Exception as e:
                    self._json_response(500, {"error": str(e), "lines": []})

            elif container not in MIRROR_CONTAINERS:
                self.send_response(404)
                self.end_headers()

            else:
                log_path = f"{MIRROR_LOG_DIR}/{container}.log"
                try:
                    body, truncated = tail_bytes(log_path, MIRROR_RESPONSE_MAX_BYTES)
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain")
                    self.send_header("Content-Length", str(len(body)))
                    if truncated:
                        self.send_header("X-Truncated", "1")
                    self.end_headers()
                    self.wfile.write(body)
                except FileNotFoundError:
                    self.send_response(404)
                    self.end_headers()

    def do_POST(self):
        from urllib.parse import urlparse, parse_qs
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)

        if path.startswith("/approve/"):
            # Authorised by the proposal's own one-time signature, not by the admin token (which never goes on the phone).
            from config import APPROVALS
            if APPROVALS != "live":
                self._json_response(503, {"error": "approvals are in shadow mode"})
                return
            sig = (query.get("sig") or [""])[0]
            code, msg = approvals.STORE.approve(path[len("/approve/"):], sig, time.time())
            self._json_response(code, {"status": "approved" if code == 200 else "refused", "message": msg})
            return

        if path == "/approvals/test":
            if not self._require_token():
                return
            p = approvals.STORE.propose(approvals.SELFTEST, "", "end-to-end test of approve-from-phone", time.time())
            self._json_response(200 if p else 409, {"status": "proposed" if p else "not proposed (disabled, or one is already open)"})
            return

        if path == "/maintenance" or path.startswith("/action/"):
            if not self._require_token():
                return

        if path == "/maintenance":
            forced = query.get("force") == ["1"]
            set_maintenance_mode(forced=forced)
            self._json_response(200, {
                "status": "ok",
                "maintenance_seconds": MAINTENANCE_MAX_SECONDS,
                "forced": forced,
            })

        elif path.startswith("/action/"):
            action_key = path[len("/action/"):]
            if action_key not in _ACTION_MAP:
                self._json_response(404, {"error": "Unknown action"})
                return
            if query.get("confirm") != ["yes"]:
                self._json_response(400, {"error": "Pass ?confirm=yes to execute"})
                return
            name, fn = _ACTION_MAP[action_key]
            import config as _cfg
            if _cfg.COORDINATOR == "live" and name in _COORD_ACTION:
                busy = coordinator.COORD.running(time.time())
                if busy is not None:
                    self._json_response(409, {"error": f"{busy.actor}'s {busy.action.replace('_', ' ')} is still running; try again in a minute"})
                    return
            with _lock:
                if _last_action["running"]:
                    self._json_response(409, {"error": "An action is already running"})
                    return
                wait = ACTION_COOLDOWN_S.get(name, 0) - (time.time() - _last_started.get(name, 0.0))
                if wait > 0:
                    self._json_response(429, {"error": f"{name} was requested recently", "retry_after_seconds": int(wait) + 1})
                    return
                _last_started[name] = time.time()
            t = threading.Thread(target=_run_action, args=(name, fn), daemon=True)
            t.start()
            self._json_response(200, {"status": "started", "action": name})

        else:
            self.send_response(404)
            self.end_headers()

    def do_DELETE(self):
        if self.path == "/maintenance":
            if not self._require_token():
                return
            clear_maintenance_mode()
            self._json_response(200, {"status": "ok", "cleared": True})
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, format, *args):
        pass


class BoundedThreadingHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer that never runs more than MAX_CONCURRENT_REQUESTS at once: extra connections get an
    immediate 503, so a burst (or a stuck client) cannot exhaust the Pi's memory with threads."""
    daemon_threads = True

    def __init__(self, *args, max_concurrent: int = MAX_CONCURRENT_REQUESTS, **kwargs):
        super().__init__(*args, **kwargs)
        self._slots = threading.BoundedSemaphore(max_concurrent)

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            try:
                request.sendall(b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            except OSError:
                pass
            self.shutdown_request(request)
            return
        super().process_request(request, client_address)

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


def parse_bind(raw: str | None) -> list[str]:
    """`CONTROL_BIND_HOST` as a list of addresses: comma separated, blanks and repeats dropped, default every address."""
    seen: list[str] = []
    for part in (raw or "").split(","):
        part = part.strip()
        if part and part not in seen:
            seen.append(part)
    return seen or ["0.0.0.0"]


def _bind_one(host: str, port: int):
    server = BoundedThreadingHTTPServer((host, port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def start_server(bind: str | None = None, port: int = PORT, bind_fn=None, retry_s: float = 30.0):
    """Start the control server on every address in `bind` (default `CONTROL_BIND_HOST`). An address that cannot be bound
    yet (for example the tailnet address a few seconds after boot) is retried in the background, so one missing address
    never stops the others and never stops the Watchdog. Returns the servers bound so far."""
    load_maintenance()
    if not WATCHDOG_ADMIN_TOKEN:
        logger.warning("WATCHDOG_ADMIN_TOKEN is not set: the control and log routes on port %d will refuse every request", port)
    bind_fn = bind_fn or _bind_one
    servers, pending = [], []
    for host in parse_bind(CONTROL_BIND_HOST if bind is None else bind):
        try:
            servers.append(bind_fn(host, port))
        except OSError as e:
            logger.warning("Control server: cannot listen on %s:%d yet (%s); will keep trying", host, port, e.strerror or type(e).__name__)
            pending.append(host)

    def retry():
        while pending:
            time.sleep(retry_s)
            for host in list(pending):
                try:
                    servers.append(bind_fn(host, port))
                    pending.remove(host)
                    logger.info("Control server: now listening on %s:%d", host, port)
                except OSError:
                    pass
    if pending:
        threading.Thread(target=retry, daemon=True).start()
    return servers
