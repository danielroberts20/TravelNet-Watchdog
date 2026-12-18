"""
Host readiness polling for the main Pi: fetch, evaluate, summarise.

Source order: the TravelNet API (`/metadata/readiness`: DB write test, HDD mount, disk, host report), then, if
the API does not answer but the LAN is up, the restricted SSH gate's `status` verb (host report only).
This module only OBSERVES. Nothing here restarts or power-cycles anything; `summary()` feeds the recovery
ladder's veto in a later change.
"""
import json
import subprocess
from datetime import datetime, timezone

import requests

from alerting import Issue
from config import (
    GATE_SSH_KEY, HOST_REPORT_STALE_SECONDS, TRAVELNET_API_URL_LAN, WATCHDOG_TOKEN,
    TRAVELNET_LAN_HOST, TRAVELNET_SSH_USER,
)


def fetch_via_api(get=requests.get) -> dict | None:
    try:
        r = get(f"{TRAVELNET_API_URL_LAN}/metadata/readiness",
                headers={"Authorization": f"Bearer {WATCHDOG_TOKEN}"}, timeout=8)
        r.raise_for_status()
        data = r.json()
        return data if isinstance(data, dict) else None
    except Exception:
        return None


# The daily heartbeat goes out at 08:00 UTC; 30 hours without one means a day was missed (with slack for a late run).
HEARTBEAT_MISSING_SECONDS = 30 * 3600


def fetch_system_status(get=requests.get) -> dict | None:
    """TravelNet's "System OK?" read (API only), or None when it cannot be fetched."""
    try:
        r = get(f"{TRAVELNET_API_URL_LAN}/metadata/system-status",
                headers={"Authorization": f"Bearer {TRAVELNET_API_TOKEN}"}, timeout=8)
        r.raise_for_status()
        data = r.json()
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def heartbeat_issue(status: dict | None, now: float) -> Issue | None:
    """Warn when TravelNet's daily heartbeat has not gone out for a day. Alert-only. Nothing is raised when the
    read is unavailable, when no heartbeat has ever been sent (the feature is new), or when the time is unreadable."""
    sent = ((status or {}).get("daily_heartbeat") or {}).get("last_sent_at")
    if not sent:
        return None
    try:
        age = now - datetime.fromisoformat(sent.replace("Z", "+00:00")).timestamp()
    except (ValueError, AttributeError):
        return None
    if age <= HEARTBEAT_MISSING_SECONDS:
        return None
    return Issue("heartbeat_missing", "warn", "Daily heartbeat",
                 f"TravelNet's daily heartbeat has not gone out for {int(age // 3600)} h; its worker or flows may be down")


def report_state(report: dict, now: float, stale_after: float = HOST_REPORT_STALE_SECONDS) -> dict:
    try:
        age = max(0, int(now - datetime.fromisoformat(report["generated_at"]).timestamp()))
    except (KeyError, ValueError, TypeError):
        return {"state": "unreadable", "age_seconds": None, "report": report}
    state = "stale" if age > stale_after else report.get("status", "unreadable")
    return {"state": state, "age_seconds": age, "report": report}


def fetch_via_gate(now: float, run=subprocess.run) -> dict | None:
    """Fallback when the API is down: the gate's `status` verb prints the host report JSON then a container list."""
    try:
        out = run(["ssh", "-i", GATE_SSH_KEY, "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
                   "-o", "StrictHostKeyChecking=no", f"{TRAVELNET_SSH_USER}@{TRAVELNET_LAN_HOST}", "status"],
                  capture_output=True, text=True, timeout=25)
        if out.returncode != 0:
            return None
        text = out.stdout
        report, _ = json.JSONDecoder().raw_decode(text[text.index("{"):])
        if not isinstance(report, dict):
            return None
        return {"ready": None, "host_report": report_state(report, now), "source": "gate"}
    except Exception:
        return None


def evaluate(r: dict) -> list[Issue]:
    """Turn a readiness payload into issues. Missing keys (gate fallback) are treated as 'not measured'."""
    issues: list[Issue] = []
    if r.get("db_write", {}).get("ok", True) is False:
        issues.append(Issue("db_write", "critical", "Database", f"write lock test failed: {r['db_write'].get('error', 'unknown')}"))
    if r.get("hdd_mounted", {}).get("ok", True) is False:
        issues.append(Issue("hdd", "critical", "HDD", "the backup/photo drive is not mounted inside the API container"))
    if r.get("disk", {}).get("ok", True) is False:
        free = r["disk"].get("free_mb")
        issues.append(Issue("disk_low", "critical", "Disk space",
                            f"{free} MB free on the data volume" if free is not None else "cannot read free space"))
    host = r.get("host_report") or {}
    state = host.get("state")
    report = host.get("report") or {}
    if state in ("missing", "stale", "unreadable"):
        age = host.get("age_seconds")
        issues.append(Issue("host_report", "warn", "Host health monitor",
                            f"report is {state}" + (f" ({age // 60} min old)" if age else "") +
                            "; the root cron may not be running"))
    elif state == "critical":
        crit = [a.get("title", a.get("key", "?")) for a in report.get("alerts", []) if a.get("critical")][:3]
        issues.append(Issue("host_critical", "critical", "Host health", "critical: " + (", ".join(crit) or "see host report")))
    metrics = report.get("metrics") or {}
    if report.get("overloaded"):
        issues.append(Issue("overloaded", "warn", "Host overloaded",
                            f"5-min load {metrics.get('load5')} on {metrics.get('cpus')} cores, swap {metrics.get('swap_pct')}%"
                            "; recovery actions should wait, not power-cycle"))
    return issues


def clock_skew_seconds(r: dict, now: float) -> float | None:
    try:
        return now - datetime.fromisoformat(r["generated_at"]).timestamp()
    except (KeyError, ValueError, TypeError):
        return None


def summary(r: dict | None, now: float, source: str) -> dict:
    """What the rest of the Watchdog is allowed to know about the host (for the status page and the veto)."""
    if r is None:
        return {"known": False, "polled_at": now, "source": source}
    host = r.get("host_report") or {}
    report = host.get("report") or {}
    return {
        "known": True, "polled_at": now, "source": source, "ready": r.get("ready"),
        "report_state": host.get("state"), "storage_trouble": bool(report.get("storage_trouble")),
        "overloaded": bool(report.get("overloaded")), "metrics": report.get("metrics") or {},
        # for the cross-check (crosscheck.py): which alerts the monitor itself listed, and when it last ran
        "report_generated": _epoch(report.get("generated_at")), "report_maintenance": bool(report.get("maintenance")),
        "alert_keys": [a.get("key") for a in report.get("alerts", []) if isinstance(a, dict) and a.get("key")],
        "crashed_checks": list(report.get("crashed_checks") or []),
    }


def _epoch(value) -> float | None:
    try:
        dt = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp()
