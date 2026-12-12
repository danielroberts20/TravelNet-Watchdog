"""
Escalation state that survives a Watchdog restart, and the cap on automatic power cycles.

Why: the Watchdog Pi can reboot on its own (under-voltage). Without saved state every reboot restarts the
escalation ladder from zero, forgets what it already tried, and can power-cycle the production Pi again and again.

Two things live here:
  * a small JSON file (written atomically, only when something changed) holding the counters and "already
    alerted" flags, restored at start-up;
  * `power_cycle_decision`, the rule that limits automatic power cycles per outage.

Everything here is pure or touches only the state file, so it is unit-tested without the monitoring loop.
"""
import json
import logging
import os
import tempfile
from typing import Optional

log = logging.getLogger(__name__)

# Counters and flags that describe "where we are in this outage". Cleared if the saved copy is stale.
OUTAGE_FIELDS = {
    "consecutive_failures": int, "shelly_failures": int, "cloudflare_failures": int,
    "ssh_failures": int, "prefect_failures": int,
    "notified_watchdog": bool, "notified_prefect": bool, "notified_shelly": bool,
    "notified_cloudflare": bool, "notified_ssh": bool,
}
# Always restored, however old: they are what stops a rebooting Watchdog repeating itself.
ALWAYS_FIELDS = {
    "last_recovery_at": float, "power_cycles": int, "last_power_cycle_at": float,
    "final_alert_at": float, "notified_final": bool, "last_start_alert_at": float,
}


def load_state(path: str) -> dict:
    """The saved state, or {} if the file is missing, unreadable or not a JSON object (never raises)."""
    try:
        with open(path, "r") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_state(path: str, state: dict) -> bool:
    """Write atomically (temp file + rename), so a power cut leaves the old file or the new one, never half."""
    directory = os.path.dirname(path) or "."
    try:
        fd, tmp = tempfile.mkstemp(prefix=".state-", dir=directory)
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(state, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        return True
    except Exception as e:      # a full disk or read-only fs must never stop the monitoring loop
        log.warning("Could not save Watchdog state: %s", e)
        return False


def _coerce(value, kind):
    if kind is bool:
        return value if isinstance(value, bool) else None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return kind(value)


def restore(saved: dict, now: float, max_age_seconds: float) -> dict:
    """The values to start from: defaults, overlaid with whatever in `saved` is valid.

    `saved["saved_at"]` older than `max_age_seconds` means the Watchdog was off for a while: the per-outage
    counters are then meaningless and are dropped, but the power-cycle bookkeeping is always kept.
    A saved time in the future means the clock was not yet synced at boot (the Pi has no RTC): the state is
    treated as fresh, and `last_recovery_at` is clamped so the cooldown cannot be stuck waiting for a date that
    has not arrived.
    """
    out = {k: (False if t is bool else t(0)) for k, t in {**OUTAGE_FIELDS, **ALWAYS_FIELDS}.items()}
    saved_at = _coerce(saved.get("saved_at"), float)
    age = None if saved_at is None else now - saved_at
    stale = age is not None and age > max_age_seconds
    fields = dict(ALWAYS_FIELDS) if (stale or saved_at is None) else {**OUTAGE_FIELDS, **ALWAYS_FIELDS}
    for key, kind in fields.items():
        value = _coerce(saved.get(key), kind)
        if value is not None:
            out[key] = value
    for key in ("last_recovery_at", "last_power_cycle_at", "final_alert_at", "last_start_alert_at"):
        out[key] = min(out[key], now)
    # Which host issues were already announced: kept however old, so a reboot does not re-announce them.
    out["observer"] = saved.get("observer") if isinstance(saved.get("observer"), dict) else {}
    out["container_recovery"] = saved.get("container_recovery") if isinstance(saved.get("container_recovery"), dict) else {}
    out["cert_notified"] = saved.get("cert_notified") if isinstance(saved.get("cert_notified"), dict) and not stale else {}
    return out


def power_cycle_decision(count: int, last_at: float, now: float, max_cycles: int,
                         rearm_seconds: float) -> tuple[str, int]:
    """May the Watchdog power-cycle the Pi automatically? Returns ("go", new_count) or ("capped", count).

    At most `max_cycles` per outage. The allowance is restored when the outage ends (TravelNet healthy again,
    handled by the caller) or when `rearm_seconds` have passed since the last cycle, so a forgotten outage is not
    left unattended forever. Manual power cycles from the web page are not counted and not blocked.
    """
    if last_at and (now - last_at) > rearm_seconds:
        count = 0
    if count < max_cycles:
        return "go", count + 1
    return "capped", count


def start_alert_due(last_alert_at: float, now: float, quiet_seconds: float) -> bool:
    """Should the "Watchdog started" push be sent? Not if one went out within `quiet_seconds`.

    The Pi can reboot repeatedly (under-voltage); every boot pushing "started" is noise. A restore clamps a saved
    time in the future (clock not synced yet) to `now`, which counts as recent, so a lagging clock stays quiet too.
    """
    return not last_alert_at or (now - last_alert_at) >= quiet_seconds
