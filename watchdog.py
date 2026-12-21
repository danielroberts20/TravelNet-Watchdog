"""
Watchdog main loop.

Monitors the TravelNet Pi and takes escalating recovery actions on failure.

Failure counting
----------------
consecutive_failures increments every cycle that travelnet_healthy is False (outside
maintenance mode), and resets to 0 on the first healthy cycle.

Initial alert
-------------
At 3 consecutive failures the watchdog sends a Pushcut alert (once, no cooldown gate).

Confirmed-down diagnosis
------------------------
Each check has a per-check threshold (INTERNET/API/SSH_FAIL_THRESHOLD) that must be
met before a subsystem is treated as "confirmed down". Confirmed-down flags are
evaluated on every cycle where cooldown has elapsed:

  internet_confirmed_down  — not internet_ok AND consecutive_failures >= INTERNET_FAIL_THRESHOLD
  api_confirmed_down       — not api_ok      AND consecutive_failures >= API_FAIL_THRESHOLD
  ssh_confirmed_down       — not ssh_ok      AND ssh_failures         >= SSH_FAIL_THRESHOLD

Recovery action decision tree (first matching branch wins)
----------------------------------------------------------
  internet confirmed down
      → alert only; no SSH or power-cycle action can succeed

  SSH confirmed down, internet up
      → at ≥ 5 failures: Shelly power cycle (only remaining option)

  API confirmed down (internet + SSH up), legacy ladder (ACTION_MODE=shadow, the default)
      → at ≥  5 failures: Docker restart via LAN SSH
      → at ≥ 10 failures: Pi reboot via LAN SSH
      → at ≥ 15 failures: Shelly power cycle
  ACTION_MODE=live uses ladder.decide_v2 instead: restart the API container (5), restart the stack (8), graceful
  reboot (11), power cycle (15), all through the restricted SSH gate; recovery is held while the host reports
  overload and the power cycle is withheld while it reports storage trouble (see ladder.py). In shadow mode the new
  ladder only logs and pushes what it would have done. The rebuild rung no longer exists in either mode.

All recovery actions are gated by RECOVERY_COOLDOWN_SECONDS between attempts.
SSH actions use the LAN IP (TRAVELNET_LAN_HOST) exclusively.

Tailscale is no longer load-bearing anywhere in this ladder. travelnet_healthy is
now `lan_ok AND api_ok` (check_lan_ping() pinging TRAVELNET_LAN_HOST), not
`tailscale_ok AND api_ok`. check_tailscale_ping() and check_cloudflare() still run
every cycle and are still alerted on independently, but neither feeds
travelnet_healthy or triggers any recovery action — they're monitor-only signals
now (per explicit decision: Cloudflare stays notification-only, not folded into
the health boolean or the recovery ladder).

Recovery confirmation
---------------------
consecutive_successes increments on every healthy cycle and resets on any unhealthy
cycle. A recovery notification is sent only after RECOVERY_THRESHOLD consecutive clean
cycles, at which point all per-check failure counters are also reset.

Maintenance mode
----------------
When maintenance mode is active, consecutive_failures is not incremented and all
recovery actions are suppressed.
"""

import time
import logging
from datetime import datetime, UTC
from urllib.parse import urlparse
import requests

from checks import (
    check_internet,
    check_lan_ping,
    check_tailscale_ping,
    check_api,
    check_shelly,
    check_cloudflare,
    check_router_and_public,
    check_ssh,
    check_prefect_server,
    check_prefect_serve,
    check_prefect_recent_flow,
    check_cert_expiry,
    )
from actions import (ssh_restart_docker, ssh_reboot_travelnet, shelly_power_cycle,
                     gate_restart_api, gate_restart_stack, gate_reboot, gate_restart_container, gate_ping)
from notify import notify, notify_with_actions
from dns_pin import pin_host_to_ip
from cert_pin import PinnedFingerprintAdapter, leaf_fingerprint_from_file
from config import (
    CHECK_INTERVAL_SECONDS,
    RECOVERY_COOLDOWN_SECONDS,
    RECOVERY_THRESHOLD,
    INCIDENT_LOG_PATH, INCIDENT_OPEN_PATH, OUTAGE_LOG_PATH, OUTAGE_OPEN_PATH, CONNLOG_PATH, HISTORY_PATH, ACTION_LOG_PATH,
    TRAVELNET_HEARTBEAT_URL,
    TRAVELNET_LAN_HOST,
    WATCHDOG_TOKEN,
    WATCHDOG_HEALTHCHECK_IO_PING_URL,
    CERT_PATH,
    FAILURE_THRESHOLD_LADDER,
    PREFECT_ALERT_THRESHOLD,
    MIRROR_INTERVAL_CYCLES,
    INTERNET_FAIL_THRESHOLD,
    API_FAIL_THRESHOLD,
    SSH_FAIL_THRESHOLD,
    STATE_PATH,
    STATE_MAX_AGE_SECONDS,
    MAX_AUTO_POWER_CYCLES,
    POWER_CYCLE_REARM_SECONDS,
    FINAL_ALERT_REPEAT_SECONDS,
    STARTUP_ALERT_QUIET_SECONDS,
    ACTION_MODE,
    OVERLOAD_HOLD_SECONDS,
    HOST_FRESH_SECONDS,
    CONTAINER_RECOVERY, CONTAINER_RECOVERY_NAMES, CONTAINER_GRACE_SECONDS, CONTAINER_COOLDOWN_SECONDS,
    CONTAINER_RESTART_BUDGET, CONTAINER_BUDGET_WINDOW_SECONDS, APPROVALS, APPROVAL_TTL_SECONDS, APPROVAL_BASE_URL,
    WATCHDOG_ADMIN_TOKEN, COORDINATOR,
)
import approvals
import coordinator
import container_recovery
import healthcheck
import ladder
import recovery_state
from observer import Observer
from alerting import Issue
from incidents import IncidentLog
from outagewatch import OutageWatch
from connlog import ConnLog
import history
import actionlog
from server import (
    start_server,
    is_maintenance_mode,
    clear_maintenance_mode,
    _push_to_pico,
    _push_maintenance_to_pico,
    is_maintenance_forced,
    update_watchdog_state,
    last_manual_action,
)
from logging.handlers import RotatingFileHandler
from log_mirror import mirror_travelnet_logs

_HEARTBEAT_HOST = urlparse(TRAVELNET_HEARTBEAT_URL).hostname

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    handlers=[
        logging.StreamHandler(),
        RotatingFileHandler(
            "/home/dan/watchdog/watchdog.log",
            maxBytes=5 * 1024 * 1024,  # 5MB
            backupCount=5,
        ),
    ],
)
log = logging.getLogger(__name__)
notified_prefect = False
notified_watchdog = False
notified_shelly = False
notified_cloudflare = False
notified_ssh = False
notified_final = False
notified_maintenance = False

LADDER_CFG = ladder.LadderConfig(
    cooldown_seconds=RECOVERY_COOLDOWN_SECONDS,
    internet_fail_threshold=INTERNET_FAIL_THRESHOLD,
    api_fail_threshold=API_FAIL_THRESHOLD,
    ssh_fail_threshold=SSH_FAIL_THRESHOLD,
    overload_hold_seconds=OVERLOAD_HOLD_SECONDS,
)
_cert_notified: dict = {}  # cert name → "warn"|"critical"|"expired"|"missing"|None


def _handle_cert_alerts(cert_results: list) -> None:
    """Fire Pushcut alerts on threshold crossings; dedup so each level fires once per cert."""
    for cert in cert_results:
        name   = cert["name"]
        status = cert["status"]
        days   = cert.get("days_remaining")
        prev   = _cert_notified.get(name)

        if status == "expired" and prev != "expired":
            notify("🔴 TLS Cert Expired", f"{name} has expired — renew immediately.")
            _cert_notified[name] = "expired"
        elif status == "critical" and prev not in ("critical", "expired"):
            notify("🔴 TLS Cert", f"{name} expires in {days} days — renew now.")
            _cert_notified[name] = "critical"
        elif status == "warn" and prev not in ("warn", "critical", "expired"):
            notify("⚠️ TLS Cert", f"{name} expires in {days} days.")
            _cert_notified[name] = "warn"
        elif status == "missing" and prev != "missing":
            notify("⚠️ TLS Cert", f"Cert file not found on Watchdog Pi: {cert['path']}")
            _cert_notified[name] = "missing"
        elif status == "ok" and prev is not None:
            notify("✅ TLS Cert", f"{name} renewed — {days} days remaining.")
            _cert_notified[name] = None

def push_heartbeat(internet_ok, tailscale_ok, api_ok, prefect_ok, ssh_ok, consecutive_failures):
    try:
        # Re-read the fingerprint each call — CERT_PATH is refreshed monthly by the
        # existing scp cron job, so this picks up renewals with no extra plumbing.
        fingerprint = leaf_fingerprint_from_file(CERT_PATH)
        session = requests.Session()
        session.mount(f"https://{_HEARTBEAT_HOST}", PinnedFingerprintAdapter(fingerprint))
        with pin_host_to_ip(_HEARTBEAT_HOST, TRAVELNET_LAN_HOST):
            session.post(
                TRAVELNET_HEARTBEAT_URL,
                json={
                    "timestamp": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "internet_ok": internet_ok,
                    "tailscale_ok": tailscale_ok,
                    "api_ok": api_ok,
                    "prefect_ok": prefect_ok,
                    "ssh_ok": ssh_ok,
                    "consecutive_failures": consecutive_failures,
                },
                headers={"Authorization": f"Bearer {WATCHDOG_TOKEN}"},
                timeout=10,
                verify=False,  # chain check skipped deliberately — assert_fingerprint pins instead
            )
    except Exception as e:
        log.warning(f"Failed to push heartbeat: {e}")


def _note_shadow(legacy: "ladder.Decision", v2: "ladder.Decision", seen: set, push) -> None:
    """Shadow mode: say what the new ladder would have done instead, once per distinct difference per outage."""
    if not (v2.action != ladder.NONE or v2.hold or v2.veto):
        return
    key = (v2.action, v2.hold, v2.veto)
    if key in seen:
        return
    seen.add(key)
    what = "withhold the power cycle (storage trouble)" if v2.veto else (
        "hold recovery (host overloaded)" if v2.hold else f"run {v2.action}")
    log.info(f"SHADOW: new ladder would {what}; legacy ladder does {legacy.action}.")
    push("🕶️ Watchdog (shadow)", f"New ladder would {what}; legacy ladder does {legacy.action}. No change made.")


_LADDER_TO_COORD = {ladder.RESTART_API: coordinator.RESTART_API, ladder.RESTART_STACK: coordinator.RESTART_STACK,
                    ladder.RESTART: coordinator.RESTART_STACK, ladder.REBOOT: coordinator.REBOOT,
                    ladder.POWER_CYCLE: coordinator.POWER_CYCLE}
_COORD_TO_LADDER = {coordinator.RESTART_API: ladder.RESTART_API, coordinator.RESTART_STACK: ladder.RESTART_STACK,
                    coordinator.REBOOT: ladder.REBOOT, coordinator.POWER_CYCLE: ladder.POWER_CYCLE}


def _coord_gate(actor, action, target, now, mode=None, coord=None) -> bool:
    """Ask the coordinator whether this automatic action should go ahead. Never raises: if the coordinator itself fails,
    the action proceeds exactly as it would have without it."""
    try:
        return (coord or coordinator.COORD).gate(actor, action, target, now, COORDINATOR if mode is None else mode, log.info)
    except Exception as e:
        log.warning(f"Coordinator error: {type(e).__name__}: {e}")
        return True


def _coord_record(actor, action, target, ok, now, coord=None) -> None:
    try:
        (coord or coordinator.COORD).record(actor, action, target, ok, now)
    except Exception as e:
        log.warning(f"Coordinator error: {type(e).__name__}: {e}")


def _propose(action, target, reason, now, push, push_actions, store=None, mode=None, base_url=None):
    """Ask the person to approve one action. Shadow (the default) only describes it, with no button; live adds a button
    whose one-time link makes the phone POST to this Watchdog. Returns the proposal, or None if nothing new was proposed."""
    store = store or approvals.STORE
    mode = APPROVALS if mode is None else mode
    base_url = APPROVAL_BASE_URL if base_url is None else base_url
    p = store.propose(action, target, reason, now)
    if p is None:
        return None
    _announce(p, store, push, push_actions, mode, base_url)
    return p


def _announce(p, store, push, push_actions, mode, base_url) -> None:
    """Tell the person about a proposal once: shadow describes it; live adds the one-time Approve button."""
    p.announced = True
    if mode != "live" or not base_url:
        push("🕶️ Watchdog (shadow)", f"Would ask you to approve: {p.label()} ({p.reason}). No button sent.")
        return
    url = f"{base_url}/approve/{p.id}?sig={store.sign(p)}"
    push_actions("🙋 Watchdog needs you", f"{p.reason}. Approve to {p.label()}? Valid {int(store.ttl_s // 60)} min, works once.",
                 [{"name": "Approve", "url": url, "urlBackgroundOptions": {"httpMethod": "POST"}, "keepNotification": False}])
    log.info(f"Approval proposed: {p.label()} (id {p.id})")


_APPROVAL_TO_COORD = {approvals.RESTART_CONTAINER: coordinator.RESTART_CONTAINER, approvals.RESTART_STACK: coordinator.RESTART_STACK,
                      approvals.REBOOT_GRACEFUL: coordinator.REBOOT}


def _approvals_step(now, push, store=None, mode=None, fns=None, container_names=None, push_actions=None, base_url=None) -> str | None:
    """Run what the person approved since the last cycle. Never raises. Returns the action label if something ran."""
    store = store or approvals.STORE
    mode = APPROVALS if mode is None else mode
    names = CONTAINER_RECOVERY_NAMES if container_names is None else container_names
    fns = fns or {approvals.RESTART_CONTAINER: gate_restart_container, approvals.RESTART_STACK: gate_restart_stack,
                  approvals.REBOOT_GRACEFUL: gate_reboot, approvals.SELFTEST: gate_ping}
    for p in store.expire(now):
        log.info(f"Approval expired unused: {p.label()} (id {p.id})")
    for p in store.take_unannounced(now):               # a proposal made outside the loop (the test route)
        _announce(p, store, push, push_actions or notify_with_actions, mode, APPROVAL_BASE_URL if base_url is None else base_url)
    ran = None
    for p in store.take_approved(now):
        if mode != "live":
            continue
        if p.action == approvals.RESTART_CONTAINER and p.target not in names:
            push("⚠️ Watchdog", f"Refused the approved restart of {p.target}: it is not a container the Watchdog may restart.")
            continue
        push("🔄 Watchdog", f"Approved: {p.label()}. Running it now.")
        fn = fns[p.action]
        ok, detail = fn(p.target) if p.action == approvals.RESTART_CONTAINER else fn()
        log.info(f"Approved action {p.action} {p.target}: {ok} — {detail}")
        if p.action in _APPROVAL_TO_COORD:
            _coord_record("approved", _APPROVAL_TO_COORD[p.action], p.target, ok, now)
        push("✅ Watchdog" if ok else "⚠️ Watchdog", f"{p.label()}: {'done' if ok else 'failed'} — {detail[-120:]}")
        ran = f"approved:{p.action}"
    return ran


def _container_recovery_step(cr, observer, now, healthy, maintenance, seen: set, push, restart=None, propose=None) -> str | None:
    """One cycle of per-container recovery. Shadow (the default) only says what it WOULD do; it never raises.
    Returns the action label when a restart really ran, for the incident history."""
    host = ladder.host_view(observer.host, now, HOST_FRESH_SECONDS)
    live = ACTION_MODE == "live" and CONTAINER_RECOVERY == "live"
    ran = None
    for v in cr.evaluate(now, observer.containers, healthy, maintenance,
                         overloaded=host.fresh and host.overloaded, storage_trouble=host.fresh and host.storage_trouble):
        key = f"container_failing_{v.container}"
        if v.exhausted:
            observer.set_extra(Issue(key, "critical", "Container keeps failing",
                                     f"{v.container} is down and {v.why}. It needs a person: no more automatic restarts "
                                     "until the window passes.", remind_s=3600))
            if propose:
                propose(approvals.RESTART_CONTAINER, v.container, f"{v.container} keeps failing: {v.why}")
        else:
            observer.clear_extra(key)
        if v.action != container_recovery.RESTART:
            if v.container not in cr.last.get("tracking", {}):
                seen.difference_update({k for k in seen if k[0] == v.container})      # it is back: forget the episode
            continue
        if not live:
            if (v.container, v.since) not in seen:
                seen.add((v.container, v.since))
                log.info(f"SHADOW: would restart container {v.container} ({v.why}).")
                push("🕶️ Watchdog (shadow)", f"Would restart container {v.container} ({v.why}). No change made.")
            continue
        if not _coord_gate("container", coordinator.RESTART_CONTAINER, v.container, now):
            continue                                   # try again next cycle: the budget is not spent
        push("🔄 Watchdog", f"Restarting container {v.container} ({v.why}).")
        ok, detail = (restart or gate_restart_container)(v.container)
        log.info(f"Container restart {v.container}: {ok} — {detail}")
        _coord_record("container", coordinator.RESTART_CONTAINER, v.container, ok, now)
        cr.record(v.container, now)
        if not ok:
            push("⚠️ Watchdog", f"Restarting {v.container} failed: {detail[-120:]}")
        ran = f"restart_container:{v.container}"
    return ran


def run():
    global notified_prefect, notified_watchdog, notified_shelly, notified_cloudflare, notified_ssh, notified_final, notified_maintenance
    start_server()
    log.info("Watchdog starting.")

    # Restore where the last run got to: the Pi can reboot on its own (under-voltage), and a fresh start must not
    # forget what was already tried or alerted.
    saved = recovery_state.restore(recovery_state.load_state(STATE_PATH), time.time(), STATE_MAX_AGE_SECONDS)
    consecutive_failures = saved["consecutive_failures"]
    consecutive_successes = 0
    last_recovery_at = saved["last_recovery_at"]
    shelly_failures = saved["shelly_failures"]
    cloudflare_failures = saved["cloudflare_failures"]
    ssh_failures = saved["ssh_failures"]
    prefect_failures = saved["prefect_failures"]
    power_cycles = saved["power_cycles"]
    last_power_cycle_at = saved["last_power_cycle_at"]
    final_alert_at = saved["final_alert_at"]
    last_start_alert_at = saved["last_start_alert_at"]
    if recovery_state.start_alert_due(last_start_alert_at, time.time(), STARTUP_ALERT_QUIET_SECONDS):
        notify("🐕 Watchdog", "Watchdog started.")
        last_start_alert_at = time.time()
    else:
        log.info("Start-up push suppressed: one was sent within the last %s s.", STARTUP_ALERT_QUIET_SECONDS)
    notified_prefect = saved["notified_prefect"]
    notified_watchdog = saved["notified_watchdog"]
    notified_shelly = saved["notified_shelly"]
    notified_cloudflare = saved["notified_cloudflare"]
    notified_ssh = saved["notified_ssh"]
    notified_final = saved["notified_final"]
    _cert_notified.clear()
    _cert_notified.update(saved["cert_notified"])
    last_action: str | None = None          # last recovery rung that ran (for per-rung cooldowns); not persisted
    overload_hold_since: float | None = None
    hold_cycles = 0                         # cycles spent on hold this outage (discounted when picking the rung)
    shadow_seen: set = set()
    observer = Observer(notify)
    observer.load(saved["observer"], time.time())
    cont_rec = container_recovery.ContainerRecovery(
        CONTAINER_RECOVERY_NAMES, CONTAINER_GRACE_SECONDS, CONTAINER_COOLDOWN_SECONDS, CONTAINER_RESTART_BUDGET,
        CONTAINER_BUDGET_WINDOW_SECONDS)
    cont_rec.load(saved.get("container_recovery"), time.time())
    cont_shadow_seen: set = set()
    approvals.configure(WATCHDOG_ADMIN_TOKEN, APPROVAL_TTL_SECONDS)
    coordinator.reset()
    incident_log = IncidentLog(INCIDENT_LOG_PATH, INCIDENT_OPEN_PATH, close_after=RECOVERY_THRESHOLD)
    incident_log.load()
    outage_watch = OutageWatch(notify, OUTAGE_LOG_PATH, OUTAGE_OPEN_PATH)
    outage_watch.load()
    conn_log = ConnLog(CONNLOG_PATH)
    history.configure(HISTORY_PATH).load(time.time())
    actionlog.configure(ACTION_LOG_PATH)
    last_saved: dict = {}
    cycle_count = 0
    if consecutive_failures or power_cycles:
        log.info(f"Restored state: failures={consecutive_failures} power_cycles={power_cycles}")

    def _auto_power_cycle(pico_text: str, notify_text: str) -> None:
        """Power-cycle the Pi, unless the per-outage cap says stop (then alert the owner instead)."""
        global notified_final
        nonlocal power_cycles, last_power_cycle_at, last_recovery_at, final_alert_at
        now_ = time.time()
        decision, power_cycles = recovery_state.power_cycle_decision(
            power_cycles, last_power_cycle_at, now_, MAX_AUTO_POWER_CYCLES, POWER_CYCLE_REARM_SECONDS)
        if decision == "go":
            _push_to_pico("power_cycle", pico_text)
            notify("🔌 Watchdog", f"{notify_text} (automatic power cycle {power_cycles} of {MAX_AUTO_POWER_CYCLES})")
            ok, detail = shelly_power_cycle()
            log.info(f"Power cycle {power_cycles}/{MAX_AUTO_POWER_CYCLES}: {ok} — {detail}")
            _coord_record("ladder", coordinator.POWER_CYCLE, "", ok, now_)
            last_power_cycle_at = now_
            last_recovery_at = now_
            return
        if now_ - final_alert_at > FINAL_ALERT_REPEAT_SECONDS:
            log.error(f"Power-cycle cap reached ({MAX_AUTO_POWER_CYCLES}) — manual intervention needed.")
            _push_to_pico("alert", "Manual intervention needed")
            notify("🆘 Watchdog",
                   f"TravelNet is still down after {MAX_AUTO_POWER_CYCLES} automatic power cycles. "
                   "Not cycling again: manual intervention needed.")
            final_alert_at = now_
            notified_final = True

    while True:
        now = time.time()

        cycle_action = None                 # the automatic recovery action taken this cycle, for the incident history
        # --- Run all checks ---
        internet_ok, internet_detail = check_internet()
        lan_ok, lan_detail = check_lan_ping()
        tailscale_ok, tailscale_detail = check_tailscale_ping()  # monitor-only, see module docstring
        api_ok, api_detail = check_api()
        shelly_ok, shelly_detail = check_shelly()
        cloudflare_ok, cloudflare_detail = check_cloudflare()  # monitor-only, see module docstring
        ssh_tailscale_ok, ssh_lan_ok, ssh_detail = check_ssh()
        ssh_ok = ssh_tailscale_ok or ssh_lan_ok

        # Prefect checks — only if the Pi is reachable on the LAN
        if lan_ok:
            prefect_server_ok, prefect_server_detail = check_prefect_server()
            prefect_serve_ok, prefect_serve_detail = check_prefect_serve()
            prefect_flow_ok, prefect_flow_detail = check_prefect_recent_flow()
        else:
            prefect_server_ok = prefect_serve_ok = prefect_flow_ok = False
            prefect_server_detail = prefect_serve_detail = prefect_flow_detail = "LAN down"

        prefect_healthy = prefect_server_ok and prefect_serve_ok and prefect_flow_ok
        travelnet_healthy = lan_ok and api_ok

        log.info(
            f"internet={internet_ok}({internet_detail}) "
            f"lan={lan_ok}({lan_detail}) "
            f"tailscale={tailscale_ok}({tailscale_detail}) "
            f"api={api_ok}({api_detail}) "
            f"shelly={shelly_ok}({shelly_detail}) "
            f"cloudflare={cloudflare_ok}({cloudflare_detail}) "
            f"ssh={ssh_ok}({ssh_detail}) "
            f"prefect={prefect_healthy}({prefect_flow_detail}) "
        )

        # --- Secondary monitor: Prefect ---
        if prefect_healthy:
            if prefect_failures >= PREFECT_ALERT_THRESHOLD:
                if notified_prefect:
                    notify("✅ Prefect", "Prefect scheduler is healthy again.")
                    notified_prefect = False
            prefect_failures = 0
        elif lan_ok:
            prefect_failures += 1
            log.warning(
                f"Prefect unhealthy — failures: {prefect_failures} | "
                f"server={prefect_server_ok} serve={prefect_serve_ok} "
                f"flow={prefect_flow_ok}"
            )
            if prefect_failures == PREFECT_ALERT_THRESHOLD:
                if travelnet_healthy:
                    reasons = []
                    if not prefect_server_ok:
                        reasons.append(f"server: {prefect_server_detail}")
                    if not prefect_serve_ok:
                        reasons.append(f"serve process: {prefect_serve_detail}")
                    if not prefect_flow_ok:
                        reasons.append(f"recent flows: {prefect_flow_detail}")
                    notify(
                        "⚠️ Prefect",
                        "Prefect scheduler is unhealthy.\n" + "\n".join(reasons)
                    )
                    notified_prefect = True

        # --- Secondary monitor: Shelly ---
        if not shelly_ok:
            shelly_failures += 1
            if shelly_failures == FAILURE_THRESHOLD_LADDER[0]:
                notify("⚠️ Watchdog", f"Shelly plug is not responding ({shelly_detail})")
                notified_shelly = True
        else:
            if shelly_failures > 0 and notified_shelly:
                notify("✅ Watchdog", "Shelly plug is back online.")
                notified_shelly = False
            shelly_failures = 0

        # --- Secondary monitor: Cloudflare ---
        # Suppress counter and alert when maintenance mode is active.
        if not cloudflare_ok:
            if not is_maintenance_mode():
                cloudflare_failures += 1
                if cloudflare_failures == FAILURE_THRESHOLD_LADDER[0]:
                    if travelnet_healthy:
                        notify("⚠️ Watchdog", f"Public path (api.travelnet.dev) unresponsive ({cloudflare_detail}).\nYou should manually fallback to Tailnet address.")
                        notified_cloudflare = True
        else:
            if cloudflare_failures > 0 and notified_cloudflare:
                notify("✅ Watchdog", "Cloudflare Tunnel is back online.")
                notified_cloudflare = False
            cloudflare_failures = 0

        # --- Secondary monitor: SSH ---
        if not ssh_ok:
            ssh_failures += 1
            if ssh_failures == FAILURE_THRESHOLD_LADDER[0]:
                _push_to_pico("ssh_alert", "SSH unreachable — Pi may be severely down")
                notified_ssh = True
        else:
            if ssh_failures > 0 and notified_ssh:
                _push_to_pico("ssh_recovered", "SSH reachable again")
                notified_ssh = False
            ssh_failures = 0

        # --- Secondary monitor: TLS cert expiry ---
        cert_results = check_cert_expiry()
        _handle_cert_alerts(cert_results)
        cert_summary = ", ".join(
            f"{c['name']}={c['status']}({c['days_remaining']}d)" if c["days_remaining"] is not None
            else f"{c['name']}={c['status']}"
            for c in cert_results
        )
        log.info(f"certs: {cert_summary}")

        # --- Primary: TravelNet health ---
        if travelnet_healthy:
            if is_maintenance_mode() and not notified_maintenance:
                log.info("Maintenance mode active — TravelNet is healthy.")
                _push_maintenance_to_pico(True)
                notified_maintenance = True
            elif not is_maintenance_mode() and notified_maintenance:
                _push_maintenance_to_pico(False)
                notified_maintenance = False

            consecutive_successes += 1
            consecutive_failures = 0
            overload_hold_since = None
            hold_cycles = 0
            last_action = None
            shadow_seen.clear()
            # only the recovery ladder's own notices: the per-container recovery keeps its own while TravelNet is healthy
            observer.clear_extra("recovery_hold")
            observer.clear_extra("power_cycle_withheld")
            if consecutive_successes == RECOVERY_THRESHOLD:
                # The outage is over, whether or not we alerted about it (we may have been off): re-arm the allowance.
                power_cycles = 0
                last_power_cycle_at = 0.0
                final_alert_at = 0.0
                notified_final = False
            if consecutive_successes == RECOVERY_THRESHOLD and notified_watchdog:
                log.info("TravelNet recovered.")
                _push_to_pico("recovered", "System recovered")
                notify("✅ TravelNet", f"TravelNet is back online. Healthy for {RECOVERY_THRESHOLD} consecutive cycles.")
                notified_watchdog = False
                shelly_failures = 0
                cloudflare_failures = 0
                ssh_failures = 0
                prefect_failures = 0
            if is_maintenance_mode() and not is_maintenance_forced():
                clear_maintenance_mode()
                log.info("Maintenance mode cleared — TravelNet is back.")
                _push_maintenance_to_pico(False)
                notified_maintenance = False
        else:
            consecutive_successes = 0
            if not is_maintenance_mode():
                _push_maintenance_to_pico(False)
                notified_maintenance = False

            if is_maintenance_mode():
                log.info(
                    f"Maintenance mode active — suppressing recovery. "
                    f"consecutive_failures={consecutive_failures} "
                    f"internet={internet_ok} lan={lan_ok} api={api_ok}"
                )
                if not notified_maintenance:
                    _push_maintenance_to_pico(True)
                    notified_maintenance = True
            else:
                consecutive_failures += 1
                log.warning(f"TravelNet unhealthy — consecutive failures: {consecutive_failures}")

                if consecutive_failures == FAILURE_THRESHOLD_LADDER[0] and not notified_watchdog:
                    log.warning("Threshold reached — alerting.")
                    _push_to_pico("alert", "API unreachable — Watchdog is monitoring")
                    notify("⚠️ Watchdog", f"TravelNet is not responding. ({consecutive_failures} failures)")
                    notified_watchdog = True

                host_view = ladder.host_view(observer.host, now, HOST_FRESH_SECONDS)
                v2 = ladder.decide_v2(consecutive_failures, now, last_recovery_at, last_action, internet_ok, api_ok,
                                      ssh_ok, ssh_failures, host_view, overload_hold_since, LADDER_CFG,
                                      rung_failures=consecutive_failures - hold_cycles)
                if ACTION_MODE == "live":
                    decision = v2
                else:
                    decision = ladder.decide(consecutive_failures, now, last_recovery_at, internet_ok, api_ok,
                                             ssh_ok, ssh_failures, LADDER_CFG)
                    _note_shadow(decision, v2, shadow_seen, notify)
                if decision.log:
                    log.warning(decision.log)
                if decision.hold:
                    hold_cycles += 1
                    if overload_hold_since is None:
                        overload_hold_since = now
                    observer.set_extra(Issue("recovery_hold", "warn", "Recovery on hold",
                                             "the host reports overload; recovery waits (up to "
                                             f"{OVERLOAD_HOLD_SECONDS // 60} min) before acting", remind_s=3600))
                else:
                    observer.clear_extra("recovery_hold")
                if decision.veto:
                    observer.set_extra(Issue("power_cycle_withheld", "critical", "Power cycle withheld",
                                             "TravelNet is down but the host reports storage trouble, so no automatic "
                                             "power cycle will run. Decide manually (status page power-cycle button)."))
                    try:
                        _propose(approvals.REBOOT_GRACEFUL, "", "TravelNet is down and the host reports storage trouble, "
                                 "so no automatic power cycle will run", now, notify, notify_with_actions)
                    except Exception as e:
                        log.warning(f"Approval proposal error: {type(e).__name__}: {e}")
                if decision.action != ladder.NONE and not _coord_gate("ladder", _LADDER_TO_COORD.get(decision.action, coordinator.RESTART_STACK), "", now):
                    decision = ladder.Decision()      # someone else just acted or is acting: wait, do not spend this rung
                if decision.action == ladder.POWER_CYCLE:
                    _auto_power_cycle(decision.pico, decision.notify)
                    last_action = decision.action
                    cycle_action = decision.action
                elif decision.action in (ladder.REBOOT, ladder.RESTART, ladder.RESTART_API, ladder.RESTART_STACK):
                    _push_to_pico("reboot" if decision.action == ladder.REBOOT else "docker_start", decision.pico)
                    notify("🔄 Watchdog", decision.notify)
                    if decision.action == ladder.REBOOT:
                        ok, detail = gate_reboot() if ACTION_MODE == "live" else ssh_reboot_travelnet()
                        log.info(f"Reboot: {ok} — {detail}")
                    elif decision.action == ladder.RESTART_API:
                        ok, detail = gate_restart_api()
                        log.info(f"API container restart: {ok} — {detail}")
                    elif decision.action == ladder.RESTART_STACK:
                        ok, detail = gate_restart_stack()
                        log.info(f"Docker stack restart: {ok} — {detail}")
                    else:
                        ok, detail = ssh_restart_docker()
                        log.info(f"Docker restart: {ok} — {detail}")
                    _coord_record("ladder", _LADDER_TO_COORD.get(decision.action, coordinator.RESTART_STACK), "", ok, now)
                    last_recovery_at = now
                    last_action = decision.action
                    cycle_action = decision.action

        # --- Actions the ladder did not take (the owner's buttons, the phone) start its cooldown too ---
        try:
            for e in coordinator.COORD.take_foreign():
                rung = _COORD_TO_LADDER.get(e.action)
                if rung and e.finished and e.finished > last_recovery_at:
                    if COORDINATOR == "live":
                        last_recovery_at, last_action = e.finished, rung
                        log.info(f"Coordinator: the ladder's cooldown now starts from {e.actor}'s {e.action}")
                    else:
                        log.info(f"SHADOW: the ladder's cooldown would start from {e.actor}'s {e.action}")
        except Exception as e:
            log.warning(f"Coordinator error: {type(e).__name__}: {e}")

        # --- Host observer: readiness, flapping, self-health, reminders (alert-only; must never break the loop) ---
        try:
            # A monotonic reading lets the alerts notice a clock jump (NTP stepping the RTC-less Pi after a boot).
            mono = time.monotonic() if hasattr(time, "monotonic") else None
            observer.cycle(cycle_count, now, lan_ok, api_ok, travelnet_healthy, is_maintenance_mode(), mono,
                           internet_ok=internet_ok, tailscale_ok=tailscale_ok)
        except Exception as e:
            log.warning(f"Host observer error: {type(e).__name__}: {e}")

        # --- Per-container recovery (shadow unless CONTAINER_RECOVERY=live and ACTION_MODE=live; never breaks the loop) ---
        try:
            ran = _container_recovery_step(cont_rec, observer, now, travelnet_healthy, is_maintenance_mode(),
                                           cont_shadow_seen, notify,
                                           propose=lambda a, t, r: _propose(a, t, r, now, notify, notify_with_actions))
            cycle_action = cycle_action or ran
        except Exception as e:
            log.warning(f"Container recovery error: {type(e).__name__}: {e}")

        # --- Approved-from-phone actions (live only; one tap, one action, once; never breaks the loop) ---
        try:
            approved = _approvals_step(now, notify)
            if approved:
                cycle_action = cycle_action or approved
                if approved in ("approved:" + approvals.RESTART_STACK, "approved:" + approvals.REBOOT_GRACEFUL):
                    last_recovery_at = now          # the ladder gives the approved action its cooldown
        except Exception as e:
            log.warning(f"Approvals error: {type(e).__name__}: {e}")

        # --- Incident history (observe only; never breaks the loop) ---
        try:
            incident_log.observe(
                now, travelnet_healthy, is_maintenance_mode(),
                {"internet": internet_ok, "lan": lan_ok, "api": api_ok, "ssh": ssh_ok, "prefect": prefect_healthy,
                 "tailscale": tailscale_ok, "cloudflare": cloudflare_ok, "shelly": shelly_ok},
                action=cycle_action, failures=consecutive_failures, host=observer.host,
                manual=last_manual_action(), mono=time.monotonic() if hasattr(time, "monotonic") else None)
        except Exception as e:
            log.warning(f"Incident history error: {type(e).__name__}: {e}")

        # --- Outage watch: classify an internet outage (internet only vs power) and push when it ends (observe only) ---
        outage_watch.observe(now, time.monotonic() if hasattr(time, "monotonic") else None, internet_ok, lan_ok,
                             is_maintenance_mode())
        # --- Connectivity log: router vs 1.1.1.1, written on change (observe only; never breaks the loop) ---
        try:
            router_ok, public_ok = check_router_and_public()
            conn_log.observe(now, time.monotonic() if hasattr(time, "monotonic") else None, router_ok, public_ok)
        except Exception as e:
            log.warning(f"Connectivity log error: {type(e).__name__}: {e}")

        # --- Check history for the admin page (observe only; never raises) ---
        history.HISTORY.observe(
            time.time(), {"internet": internet_ok, "lan": lan_ok, "tailscale": tailscale_ok, "api": api_ok,
                          "shelly": shelly_ok, "cloudflare": cloudflare_ok, "prefect": prefect_healthy,
                          "ssh_tailscale": ssh_tailscale_ok, "ssh_lan": ssh_lan_ok}, observer.host)

        # --- Log mirror ---
        cycle_count += 1
        if cycle_count % MIRROR_INTERVAL_CYCLES == 0:
            try:
                mirror_travelnet_logs()
            except Exception as e:
                log.warning(f"Log mirror error: {e}")

        # --- Persist escalation state (only when something changed) ---
        snapshot = {
            "consecutive_failures": consecutive_failures, "shelly_failures": shelly_failures,
            "cloudflare_failures": cloudflare_failures, "ssh_failures": ssh_failures,
            "prefect_failures": prefect_failures, "last_recovery_at": last_recovery_at,
            "power_cycles": power_cycles, "last_power_cycle_at": last_power_cycle_at,
            "final_alert_at": final_alert_at, "last_start_alert_at": last_start_alert_at, "notified_watchdog": notified_watchdog,
            "notified_prefect": notified_prefect, "notified_shelly": notified_shelly,
            "notified_cloudflare": notified_cloudflare, "notified_ssh": notified_ssh,
            "notified_final": notified_final, "cert_notified": dict(_cert_notified),
            "observer": observer.state(), "container_recovery": cont_rec.state(),
        }
        if snapshot != last_saved or cycle_count % 10 == 0:      # a heartbeat every ~10 cycles keeps saved_at fresh
            if recovery_state.save_state(STATE_PATH, {**snapshot, "saved_at": time.time()}):
                last_saved = snapshot

        # --- Heartbeat and sleep (unconditional) ---
        push_heartbeat(internet_ok, tailscale_ok, api_ok, prefect_healthy, ssh_ok, consecutive_failures)
        healthcheck.ping(WATCHDOG_HEALTHCHECK_IO_PING_URL)   # off-site dead-man's switch: stops arriving if this loop or the network dies
        update_watchdog_state(
            consecutive_failures=consecutive_failures,
            consecutive_successes=consecutive_successes,
            shelly_failures=shelly_failures,
            last_recovery_at=last_recovery_at,
            internet_ok=internet_ok,
            lan_ok=lan_ok,
            tailscale_ok=tailscale_ok,
            api_ok=api_ok,
            shelly_ok=shelly_ok,
            cloudflare_ok=cloudflare_ok,
            prefect_ok=prefect_healthy,
            prefect_failures=prefect_failures,
            cloudflare_failures=cloudflare_failures,
            ssh_tailscale_ok=ssh_tailscale_ok,
            ssh_lan_ok=ssh_lan_ok,
            last_check_at=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            internet_detail=internet_detail,
            lan_detail=lan_detail,
            tailscale_detail=tailscale_detail,
            api_detail=api_detail,
            shelly_detail=shelly_detail,
            cloudflare_detail=cloudflare_detail,
            prefect_detail="",
            ssh_detail=ssh_detail,
            certs=cert_results,
            host=observer.host,
            data=observer.data,
            xcheck=getattr(observer, "xcheck", None),
            coordinator=coordinator.COORD.view(now, COORDINATOR),
            approvals={"mode": APPROVALS if APPROVAL_BASE_URL else "shadow", "pending": approvals.STORE.status(now)},
            container_recovery={"mode": "live" if (ACTION_MODE == "live" and CONTAINER_RECOVERY == "live") else "shadow", **cont_rec.last},
            incidents=incident_log.status(),
            action_mode=ACTION_MODE,
        )
        time.sleep(CHECK_INTERVAL_SECONDS)


if __name__ == "__main__":
    run()
