"""
Minimal HTTP server exposing watchdog status endpoints.
Runs in a background thread alongside the main monitoring loop.
"""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import ipaddress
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
from config import (ADMIN_TAILSCALE_DEVICES, ADMIN_TAILSCALE_LOGIN, CONTROL_BIND_HOST, INCIDENT_LOG_PATH, INCIDENT_OPEN_PATH,
                    MAINTENANCE_PATH, WATCHDOG_ADMIN_TOKEN, WATCHDOG_READ_TOKEN)
import actionlog
import adminview
import history
from incidents import IncidentLog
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
# What the admin page shows for each manual action. "production" ones change the TravelNet Pi; "pc" ones only the compute PC.
_ACTION_INFO = {
    "restart-docker":   ("Restart Docker stack", "production", "Restarts the TravelNet Docker stack. The API is down for a minute or two."),
    "rebuild-docker":   ("Rebuild Docker stack", "production", "Rebuilds and restarts the TravelNet containers. Slower: several minutes of downtime."),
    "reboot-travelnet": ("Reboot TravelNet Pi", "production", "Reboots the TravelNet Pi. Everything on it is down for a few minutes."),
    "power-cycle":      ("Power cycle TravelNet Pi", "production", "Cuts mains power to the TravelNet Pi through the Shelly plug, then restores it. A hard stop: use it only when a reboot cannot work."),
    "wake-pc":          ("Wake the PC", "pc", "Sends a Wake-on-LAN packet to the compute PC."),
    "shutdown-pc":      ("Shut down the PC", "pc", "Shuts down the compute PC over SSH."),
}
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
    started = time.time()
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
    actionlog.LOG.record({"t": time.time(), "event": "action", "name": name, "status": "ok" if ok else "failed",
                          "detail": str(detail)[:200], "duration_s": int(time.time() - started)})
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


# The admin page is plain static files in ./web (no build step). Only these names are served, so no path is ever
# built from the request and nothing outside the folder can be read.
_WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")
_WEB_FILES = {"index.html": "text/html; charset=utf-8", "app.css": "text/css; charset=utf-8",
              "app.js": "application/javascript; charset=utf-8"}
_WEB_CSP = ("default-src 'self'; style-src 'self'; script-src 'self'; connect-src 'self'; "
            "img-src 'self' data:; frame-ancestors 'none'")


def _address(raw: str | None):
    """`raw` as one IP address, or None. A list of addresses is not one address, so it never matches."""
    try:
        return ipaddress.ip_address((raw or "").strip())
    except ValueError:
        return None


def parse_devices(raw: str | None) -> set:
    """The device addresses in a comma-separated setting; anything that is not an address is skipped."""
    return {a for a in map(_address, (raw or "").split(",")) if a is not None}


class Handler(BaseHTTPRequestHandler):
    # Without this, a single stalled/slow client blocks the request-reading
    # step forever; combined with a single-threaded server that wedges every
    # later connection behind it until the OS backlog fills and everyone times out.
    timeout = 10

    def _peer_ip(self) -> str:
        return self.client_address[0]

    def _via_local_proxy(self) -> bool:
        """The connection comes from this Pi itself: Tailscale Serve proxies to 127.0.0.1. Only then are the headers that
        Serve sets (`Tailscale-User-Login`, `X-Forwarded-For`, `X-Forwarded-Host`) believed."""
        return self._peer_ip() in ("127.0.0.1", "::1")

    def _tailnet_login(self) -> str | None:
        """The Tailscale login that may use the protected routes without the token, or None. All of these must hold:
        `ADMIN_TAILSCALE_LOGIN` is set, the request came through Tailscale Serve on this Pi, Serve names exactly that login,
        and the calling device is listed in `ADMIN_TAILSCALE_DEVICES`. A request that reaches the port directly, from the
        LAN or the tailnet, has another peer address, so a forged header there is ignored."""
        want = ADMIN_TAILSCALE_LOGIN
        given = self.headers.get("Tailscale-User-Login", "")
        if (want and given and self._via_local_proxy()
                and hmac.compare_digest(given.lower().encode("utf-8"), want.lower().encode("utf-8"))
                and _address(self.headers.get("X-Forwarded-For")) in parse_devices(ADMIN_TAILSCALE_DEVICES)):
            return given
        return None

    def _page_origin(self) -> str | None:
        """Where a browser says the request was made: "own" (this Watchdog's page), "other" (anywhere else), or None when
        it says nothing, as with curl and the maintenance scripts."""
        site = self.headers.get("Sec-Fetch-Site")
        origin = self.headers.get("Origin")
        if site is None and origin is None:
            return None
        if site is not None and site.strip().lower() != "same-origin":
            return "other"
        if origin is not None:
            host = self.headers.get("X-Forwarded-Host") if self._via_local_proxy() else None
            host = (host or self.headers.get("Host") or "").strip().lower()
            if not host or origin.strip().lower() not in (f"https://{host}", f"http://{host}"):
                return "other"
        return "own"

    def _audit(self, **fields) -> None:
        """One audit-trail entry with the caller: their address and how they were let in (token or Tailscale login)."""
        actionlog.LOG.record({"t": time.time(), "ip": self._peer_ip(), "via": getattr(self, "_auth_via", None), **fields})

    def _require_token(self, write: bool = False) -> bool:
        """True if the caller may use this route. `write` marks the routes that change something.
        Reading needs the control token, the read-only token, or the allowed Tailscale login and device through Serve.
        Changing something needs the control token or that login, never the read-only token, and is refused when a browser
        says the request came from another website; without the token it must come from this Watchdog's own page.
        Otherwise sends 401 or 403 (or 503 when no token is configured: the protected routes are never left open)."""
        origin = self._page_origin() if write else None
        if origin == "other":
            logger.warning("Control request refused: it came from another website (peer %s)", self._peer_ip())
            self._json_response(403, {"error": "Refused: use the Watchdog's own page"})
            return False
        header = self.headers.get("Authorization", "")
        given = (header[len("Bearer "):] if header.startswith("Bearer ") else "").encode("utf-8")
        if WATCHDOG_ADMIN_TOKEN and hmac.compare_digest(given, WATCHDOG_ADMIN_TOKEN.encode("utf-8")):
            self._auth_via = "token"
            return True
        login = self._tailnet_login()
        if login:
            if write and origin != "own":
                self._json_response(403, {"error": "Refused: use the Watchdog's own page, or send the control token"})
                return False
            self._auth_via = "tailscale:" + login
            return True
        if WATCHDOG_READ_TOKEN and hmac.compare_digest(given, WATCHDOG_READ_TOKEN.encode("utf-8")):
            if write:
                self._json_response(403, {"error": "This token can only read"})
                return False
            self._auth_via = "read-token"
            return True
        if not WATCHDOG_ADMIN_TOKEN:
            self._json_response(503, {"error": "Control token is not configured on the Watchdog"})
            return False
        self._json_response(401, {"error": "Unauthorised"})
        return False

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

        if path == "/" or path.startswith("/web/"):
            self._serve_web("index.html" if path == "/" else path[len("/web/"):])

        elif path == "/whoami":
            login = self._tailnet_login()
            self._json_response(200, {"tailscale": bool(login), "login": login})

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

        elif path in ("/history", "/incidents", "/self", "/settings", "/actions", "/actions/log"):
            if not self._require_token():
                return
            self._get_detail(path, query)

        else:
            self.send_response(404)
            self.end_headers()

    def _refuse(self, name: str, code: int, body: dict, why: str):
        """A refused manual action: it is told to the caller and kept in the audit trail."""
        self._audit(event="action", name=name, status="refused", detail=why)
        self._json_response(code, body)

    def _get_detail(self, path, query):
        """Read-only detail for the admin page. All of it needs the control token."""
        def number(name, default, lo, hi):
            try:
                return max(lo, min(float(query.get(name, [default])[0]), hi))
            except ValueError:
                return default
        try:
            if path == "/history":
                self._json_response(200, history.HISTORY.view(time.time(), number("hours", 24, 1, 336)))
            elif path == "/incidents":
                n = int(number("n", 100, 1, 300))
                self._json_response(200, {"incidents": IncidentLog(INCIDENT_LOG_PATH, INCIDENT_OPEN_PATH).recent(n)})
            elif path == "/self":
                self._json_response(200, adminview.self_health())
            elif path == "/actions":
                now = time.time()
                with _lock:
                    running = bool(_last_action["running"])
                    started = dict(_last_started)
                self._json_response(200, {"running": running, "actions": [
                    {"key": k, "label": label, "risk": risk, "description": desc,
                     "cooldown_s": ACTION_COOLDOWN_S.get(_ACTION_MAP[k][0], 0),
                     "cooldown_left_s": max(0, int(ACTION_COOLDOWN_S.get(_ACTION_MAP[k][0], 0) - (now - started.get(_ACTION_MAP[k][0], 0.0))))}
                    for k, (label, risk, desc) in _ACTION_INFO.items() if k in _ACTION_MAP]})
            elif path == "/actions/log":
                self._json_response(200, {"entries": actionlog.LOG.recent(int(number("n", 50, 1, 300)))})
            else:
                import config
                self._json_response(200, {"settings": adminview.safe_settings(config)})
        except Exception as e:
            self._json_response(500, {"error": f"{type(e).__name__}"})

    def _serve_web(self, name: str):
        ctype = _WEB_FILES.get(name)
        try:
            if ctype is None:
                raise FileNotFoundError(name)
            with open(os.path.join(_WEB_DIR, name), "rb") as f:
                body = f.read()
        except OSError:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Content-Security-Policy", _WEB_CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _get_logs(self, path, query):
        if path == "/logs/sources":
            self._json_response(200, {"sources": ["watchdog"] + list(MIRROR_CONTAINERS)})
        elif path == "/logs":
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
            if not self._require_token(write=True):
                return
            p = approvals.STORE.propose(approvals.SELFTEST, "", "end-to-end test of approve-from-phone", time.time())
            self._json_response(200 if p else 409, {"status": "proposed" if p else "not proposed (disabled, or one is already open)"})
            return

        if path == "/maintenance" or path.startswith("/action/"):
            if not self._require_token(write=True):
                return

        if path == "/maintenance":
            forced = query.get("force") == ["1"]
            set_maintenance_mode(forced=forced)
            self._audit(event="maintenance", status="forced" if forced else "on")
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
                    self._refuse(name, 409, {"error": f"{busy.actor}'s {busy.action.replace('_', ' ')} is still running; try again in a minute"},
                                 f"{busy.actor}'s {busy.action} is still running")
                    return
            with _lock:
                if _last_action["running"]:
                    self._refuse(name, 409, {"error": "An action is already running"}, "another action is running")
                    return
                wait = ACTION_COOLDOWN_S.get(name, 0) - (time.time() - _last_started.get(name, 0.0))
                if wait > 0:
                    self._refuse(name, 429, {"error": f"{name} was requested recently", "retry_after_seconds": int(wait) + 1}, f"cooling down for {int(wait) + 1} s")
                    return
                _last_started[name] = time.time()
            self._audit(event="action", name=name, status="started")
            t = threading.Thread(target=_run_action, args=(name, fn), daemon=True)
            t.start()
            self._json_response(200, {"status": "started", "action": name})

        else:
            self.send_response(404)
            self.end_headers()

    def do_DELETE(self):
        if self.path == "/maintenance":
            if not self._require_token(write=True):
                return
            clear_maintenance_mode()
            self._audit(event="maintenance", status="off")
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
    if ADMIN_TAILSCALE_LOGIN and not parse_devices(ADMIN_TAILSCALE_DEVICES):
        logger.warning("ADMIN_TAILSCALE_DEVICES lists no device: every device must use the token on the Watchdog page")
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
