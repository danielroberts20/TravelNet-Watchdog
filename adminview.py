"""
Read-only facts for the admin page: how the Watchdog Pi itself is doing, and the Watchdog's own settings (an explicit
allow-list, so no token, URL, address or key can ever be shown). Nothing here changes anything.
"""
import os
import platform
import shutil
import subprocess
import time

import selfcheck

_STARTED = time.time()

# Settings that are safe to show. Anything not listed (tokens, URLs, hosts, addresses, key paths) never appears.
SETTINGS = (
    "ACTION_MODE", "SSH_TRANSPORT", "APPROVALS", "COORDINATOR", "CONTAINER_RECOVERY",
    "CHECK_INTERVAL_SECONDS", "FAILURE_THRESHOLD_LADDER", "RECOVERY_COOLDOWN_SECONDS", "RECOVERY_THRESHOLD",
    "MAX_AUTO_POWER_CYCLES", "POWER_CYCLE_REARM_SECONDS", "INTERNET_FAIL_THRESHOLD", "API_FAIL_THRESHOLD",
    "SSH_FAIL_THRESHOLD", "PREFECT_ALERT_THRESHOLD", "CERT_WARN_DAYS", "CERT_CRITICAL_DAYS",
    "HOST_POLL_CYCLES", "HOST_CONFIRM_POLLS", "DATA_POLL_CYCLES", "DATA_STALE_HOURS", "XCHECK_POLL_CYCLES",
    "XCHECK_CONTAINERS", "CONTAINER_RECOVERY_NAMES", "CONTAINER_GRACE_SECONDS", "CONTAINER_COOLDOWN_SECONDS",
    "CONTAINER_RESTART_BUDGET", "CONTAINER_BUDGET_WINDOW_SECONDS", "APPROVAL_TTL_SECONDS", "OVERLOAD_HOLD_SECONDS",
    "HOST_FRESH_SECONDS", "REMINDER_SECONDS", "STARTUP_ALERT_QUIET_SECONDS", "FINAL_ALERT_REPEAT_SECONDS",
    "FLAP_WINDOW_SECONDS", "FLAP_MIN_TRANSITIONS",
)


def safe_settings(cfg) -> dict:
    out = {}
    for name in SETTINGS:
        if hasattr(cfg, name):
            v = getattr(cfg, name)
            out[name] = v if isinstance(v, (str, int, float, bool, type(None))) else list(v) if isinstance(v, (list, tuple)) else dict(v) if isinstance(v, dict) else str(v)
    return out


def _read(path: str) -> str | None:
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return None


def _meminfo() -> dict:
    out = {}
    for line in (_read("/proc/meminfo") or "").splitlines():
        parts = line.replace(":", "").split()
        if len(parts) >= 2 and parts[1].isdigit():
            out[parts[0]] = int(parts[1]) * 1024
    return out


def self_health(run=subprocess.run, repo_dir: str | None = None, now: float | None = None) -> dict:
    now = time.time() if now is None else now
    out: dict = {"now": now, "process_uptime_s": int(now - _STARTED), "python": platform.python_version()}
    up = (_read("/proc/uptime") or "").split()
    out["uptime_s"] = int(float(up[0])) if up else None
    load = (_read("/proc/loadavg") or "").split()
    out["load"] = [float(x) for x in load[:3]] if len(load) >= 3 else None
    out["cpus"] = os.cpu_count()
    mem = _meminfo()
    out["mem_pct"] = round(100 * (1 - mem["MemAvailable"] / mem["MemTotal"]), 1) if mem.get("MemTotal") and "MemAvailable" in mem else None
    out["swap_pct"] = round(100 * (1 - mem["SwapFree"] / mem["SwapTotal"]), 1) if mem.get("SwapTotal") else 0.0
    disk = selfcheck.read_disk("/")
    out["disk"] = {"free_b": disk[0], "total_b": disk[1], "used_pct": round(100 * (1 - disk[0] / disk[1]), 1)} if disk and disk[1] else None
    temp = _read("/sys/class/thermal/thermal_zone0/temp")
    out["temp_c"] = round(int(temp) / 1000, 1) if temp and temp.strip().lstrip("-").isdigit() else None
    raw = selfcheck.read_throttled(run)
    out["throttled"] = None if raw is None else {"raw": f"{raw:#x}", **selfcheck.decode_throttled(raw)}
    try:
        ntp = run(["timedatectl", "show", "-p", "NTPSynchronized", "--value"], capture_output=True, text=True, timeout=5).stdout.strip()
        out["ntp_synced"] = {"yes": True, "no": False}.get(ntp)
    except Exception:
        out["ntp_synced"] = None
    try:
        rev = run(["git", "-C", repo_dir or os.path.dirname(os.path.abspath(__file__)), "rev-parse", "--short", "HEAD"],
                  capture_output=True, text=True, timeout=5).stdout.strip()
        out["version"] = rev or None
    except Exception:
        out["version"] = None
    return out
