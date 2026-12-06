"""
Issue tracking with de-duplication, reminders, resolution notices and an email channel.

An `Issue` is something that is wrong right now. `AlertManager.update()` is called with the full list of
currently-confirmed issues each cycle and decides what to send:
  * a new key            -> one push (critical ones also go to the email channel)
  * a key still open     -> a reminder push every `remind_s`
  * a key that went away -> one "resolved" push
Email channel = a Healthchecks.io check: `/fail` while any critical issue is open, a plain ping once none are.

Clock jumps: the Watchdog Pi has no RTC and boots with a clock months behind until NTP steps it (seen 2026-12-05:
+15,411,987 s about 30 s after boot). When the wall clock moves differently from the monotonic clock between two
updates, every open issue's times are shifted by the jump, so no false "Still open" reminders or "was open 4281 h"
durations are sent.
All I/O is injected, so this is unit-tested without a network.
"""
import logging
from dataclasses import dataclass
from typing import Callable

log = logging.getLogger(__name__)

CLOCK_STEP_SECONDS = 120    # wall time moving this much more (or less) than monotonic time counts as a clock jump


@dataclass(frozen=True)
class Issue:
    key: str
    severity: str            # "warn" | "critical"
    title: str
    text: str
    remind_s: int | None = None
    announce_resolved: bool = True


def _fmt_duration(seconds: float) -> str:
    seconds = int(max(0, seconds))
    if seconds < 3600:
        return f"{seconds // 60} min"
    return f"{seconds // 3600} h {(seconds % 3600) // 60} min"


class AlertManager:
    def __init__(self, notify: Callable[[str, str], None],
                 email_fail: Callable[[str], None] | None = None,
                 email_clear: Callable[[], None] | None = None,
                 default_remind_s: int = 4 * 3600):
        self._notify = notify
        self._email_fail = email_fail or (lambda body: None)
        self._email_clear = email_clear or (lambda: None)
        self._default_remind_s = default_remind_s
        self.open: dict[str, dict] = {}
        self.email_down = False
        self._last_wall: float | None = None
        self._last_mono: float | None = None

    # -- persistence -------------------------------------------------------------------------------------------
    def state(self) -> dict:
        return {"open": {k: dict(v) for k, v in self.open.items()}, "email_down": self.email_down}

    def load(self, saved: dict, now: float) -> None:
        """Restore after a restart so open issues are not announced again. Times in the future are clamped."""
        self.open = {}
        for key, st in (saved.get("open") or {}).items():
            if isinstance(st, dict) and isinstance(key, str):
                self.open[key] = {
                    "first": min(float(st.get("first", now)), now), "last": min(float(st.get("last", now)), now),
                    "severity": str(st.get("severity", "warn")), "title": str(st.get("title", key)),
                    "text": str(st.get("text", "")), "announce": bool(st.get("announce", True)),
                }
        self.email_down = bool(saved.get("email_down", False))

    # -- main entry --------------------------------------------------------------------------------------------
    def _rebase_after_clock_jump(self, now: float, mono: float | None) -> None:
        """Shift open issues' times by a wall-clock jump (wall time vs monotonic time since the last update)."""
        if mono is None:
            return
        if self._last_wall is not None and self._last_mono is not None:
            step = (now - self._last_wall) - (mono - self._last_mono)
            if abs(step) >= CLOCK_STEP_SECONDS:
                for st in self.open.values():
                    st["first"] += step
                    st["last"] += step
                log.info("Clock jumped by %.0f s; shifted the times of %d open issue(s)", step, len(self.open))
        self._last_wall, self._last_mono = now, mono

    def update(self, active: list[Issue], now: float, mono: float | None = None) -> None:
        """`mono` is a monotonic clock reading for this update; with it, a wall-clock jump is detected and open
        issues are re-based (see the module notes). Without it (tests with one fake clock) nothing is shifted."""
        self._rebase_after_clock_jump(now, mono)
        keys = {i.key for i in active}
        for issue in active:
            st = self.open.get(issue.key)
            if st is None:
                self.open[issue.key] = {"first": now, "last": now, "severity": issue.severity, "title": issue.title,
                                        "text": issue.text, "announce": issue.announce_resolved}
                self._send(issue, reminder=False)
                continue
            st.update(severity=issue.severity, title=issue.title, text=issue.text, announce=issue.announce_resolved)
            if now - st["last"] >= (issue.remind_s or self._default_remind_s):
                st["last"] = now
                self._send(issue, reminder=True, open_for=now - st["first"])
        for key in [k for k in self.open if k not in keys]:
            st = self.open.pop(key)
            if st["announce"]:
                log.info("Alert resolved: %s", key)
                self._notify("✅ Host", f"Resolved: {st['title']} (was open {_fmt_duration(now - st['first'])})")
            else:
                log.info("Alert cleared (no push): %s", key)
        self._sync_email()

    def _send(self, issue: Issue, reminder: bool, open_for: float = 0.0) -> None:
        icon = "🚨" if issue.severity == "critical" else "⚠️"
        prefix = f"Still open ({_fmt_duration(open_for)}): " if reminder else ""
        log.info("Alert %s: %s (%s)", "reminder" if reminder else "new", issue.key, issue.severity)
        self._notify(f"{icon} Host", f"{prefix}{issue.title}: {issue.text}")
        if issue.severity == "critical":
            self._email_fail(f"{prefix}{issue.title}: {issue.text}")
            self.email_down = True

    def _sync_email(self) -> None:
        any_critical = any(s["severity"] == "critical" for s in self.open.values())
        if self.email_down and not any_critical:
            self._email_clear()
            self.email_down = False
