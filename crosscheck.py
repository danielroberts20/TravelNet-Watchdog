"""
Independent cross-check of the host health monitor.

The host monitor (`check_system_health.py`) is a root cron job ON the Pi it judges. If its cron stalls, a check
crashes, or its mount/disk/container logic is wrong, nothing says so. The restricted gate's read-only `probe` verb
measures the same few facts separately (mounts, disk use, newest DB backup age, running containers, with no shared
code or state). This module compares the two and raises a warning only when they DISAGREE:

    the probe sees a condition the monitor would flag, the monitor's fresh report does not list it.

Design points:
  * Timing. The report is up to 15 minutes old, so a condition the probe saw a minute ago may not be in it yet. A
    disagreement counts only when the report was generated at least a margin AFTER the probe first saw the condition
    (both timestamps are TravelNet's own clock, never this Pi's, which has no RTC), and it must hold on several
    consecutive probes.
  * Silence is not a verdict. No probe answer, a missing/stale/unreadable report, or maintenance mode changes nothing:
    the stale-report alert and the recovery ladder own those situations.
  * It only OBSERVES and alerts. Nothing here restarts, reboots or power-cycles anything.
All I/O is injected, so this is unit-tested without a network.
"""
import json
import subprocess
from datetime import datetime, timezone

from alerting import Issue
from config import GATE_SSH_KEY, TRAVELNET_LAN_HOST, TRAVELNET_SSH_USER

XCHECK_PREFIX = "xcheck_"
USABLE_REPORT_STATES = ("ok", "warn", "critical")
DAY = 24 * 3600


def fetch_probe(run=subprocess.run) -> dict | None:
    """The gate's `probe` verb: one JSON line. None on any failure (including an older gate without the verb)."""
    try:
        out = run(["ssh", "-i", GATE_SSH_KEY, "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
                   "-o", "StrictHostKeyChecking=no", f"{TRAVELNET_SSH_USER}@{TRAVELNET_LAN_HOST}", "probe"],
                  capture_output=True, text=True, timeout=25)
        if out.returncode != 0:
            return None
        data = json.loads(out.stdout.strip().splitlines()[-1])
        return data if isinstance(data, dict) and data.get("schema") == 1 else None
    except Exception:
        return None


class CrossCheck:
    def __init__(self, containers, mounts, disk_crit_pct: float = 90, backup_max_h: float = 36,
                 margin_s: float = 120, confirm: int = 2):
        self.containers, self.mounts = list(containers), list(mounts)
        self.disk_crit_pct, self.backup_max_h = disk_crit_pct, backup_max_h
        self.margin_s, self.confirm = margin_s, max(1, confirm)
        self._first_seen: dict[str, float] = {}     # monitor alert key -> probe time it was first seen (server clock)
        self._streak: dict[str, int] = {}           # consecutive probes that saw it
        self._mismatch: dict[str, int] = {}         # consecutive probes where the report also lacked it
        self._issues: dict[str, Issue] = {}
        self.last: dict = {"available": None}

    def prime(self, keys) -> None:
        """After a restart, open `xcheck_*` issues count as already confirmed so they are not re-announced."""
        for key in keys:
            mon = key[len(XCHECK_PREFIX):] if key.startswith(XCHECK_PREFIX) else key
            self._first_seen[mon], self._streak[mon], self._mismatch[mon] = 0.0, self.confirm, self.confirm

    # -- what the probe sees --------------------------------------------------------------------------------------
    def conditions(self, probe: dict) -> dict[str, tuple[str, str]]:
        """monitor alert key -> (severity, what the probe saw)."""
        found: dict[str, tuple[str, str]] = {}
        running = probe.get("running")
        if isinstance(running, list):
            for name in self.containers:
                if name not in running:
                    found[f"container_{name}"] = ("critical", f"container {name} is not running")
        mounts = probe.get("mounts") or {}
        for path, info in mounts.items():
            if not isinstance(info, dict):
                continue
            if path in self.mounts and info.get("mounted") is False:
                found[f"mount_{path}"] = ("critical", f"{path} is not mounted")
            pct = info.get("used_pct")
            if isinstance(pct, (int, float)) and pct >= self.disk_crit_pct:
                found[f"disk_{path}"] = ("critical", f"{path} is {pct:.0f}% full")
        backup = probe.get("backup") or {}
        if not backup.get("unreadable") and "newest_age_h" in backup:
            age = backup["newest_age_h"]
            if age is None:
                found["backup"] = ("warn", "there are no database backups")
            elif age >= self.backup_max_h:
                found["backup"] = ("warn", f"the newest database backup is {age:.0f} h old (limit {self.backup_max_h:.0f} h)")
        return found

    # -- compare with the host report -----------------------------------------------------------------------------
    def update(self, probe: dict | None, host: dict | None) -> list[Issue]:
        """Returns the issues that should be active. Unknown inputs leave the current ones untouched."""
        if not isinstance(probe, dict) or not isinstance(probe.get("generated_at"), (int, float)):
            self.last = {**self.last, "available": False}
            return list(self._issues.values())
        t = float(probe["generated_at"])
        seen = self.conditions(probe)
        for d in (self._first_seen, self._streak, self._mismatch):
            for key in [k for k in d if k not in seen]:
                del d[key]
        for key in seen:
            self._first_seen.setdefault(key, t)
            self._streak[key] = self._streak.get(key, 0) + 1

        host = host or {}
        usable = (host.get("known") and host.get("report_state") in USABLE_REPORT_STATES
                  and not host.get("report_maintenance") and isinstance(host.get("report_generated"), (int, float)))
        listed = set(host.get("alert_keys") or [])
        if usable:
            for key in seen:
                judged = (self._streak[key] >= self.confirm and key not in listed
                          and host["report_generated"] >= self._first_seen[key] + self.margin_s)
                if judged:
                    self._mismatch[key] = self._mismatch.get(key, 0) + 1
                else:
                    self._mismatch.pop(key, None)
            raised = {k for k in seen if self._mismatch.get(k, 0) >= self.confirm}
        else:
            raised = {k for k in seen if XCHECK_PREFIX + k in self._issues}      # no new verdicts, keep what stands
        issues: dict[str, Issue] = {}
        for key in sorted(raised):
            severity, what = seen[key]
            at = datetime.fromtimestamp(host.get("report_generated") or 0, timezone.utc).strftime("%H:%M UTC")
            crashed = host.get("crashed_checks") or []
            text = (f"{what}, seen directly by the Watchdog, but the host health monitor's report"
                    f" (generated {at}) does not list {key}."
                    + (f" Its checks that crashed: {', '.join(crashed)}." if crashed else "")
                    + " The monitor may be missing a problem.")
            issues[XCHECK_PREFIX + key] = Issue(XCHECK_PREFIX + key, severity, "Host monitor disagrees", text,
                                                remind_s=DAY if severity == "warn" else None)
        self._issues = issues
        self.last = {"available": True, "probed_at": t, "seen": sorted(seen), "disagreements": sorted(raised),
                     "report_usable": bool(usable)}
        return list(issues.values())
