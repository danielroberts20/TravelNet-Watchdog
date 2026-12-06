"""
Per-cycle observer: ties host polling, flapping, self-health and alerting together.

`Observer.cycle()` is called once per Watchdog loop iteration and must never raise or block the loop for long
(the caller also wraps it). It only observes and alerts; it takes no recovery action.
Maintenance mode pauses evaluation (nothing new is raised, nothing is resolved or reminded).
"""
import logging
import time
from typing import Callable

import requests

import host_monitor
import selfcheck
from alerting import AlertManager, Issue
from config import (
    ALERT_EMAIL_HC_URL, FLAP_MIN_TRANSITIONS, FLAP_WINDOW_SECONDS, HOST_CONFIRM_POLLS, HOST_POLL_CYCLES,
    REMINDER_SECONDS, SELFCHECK_CYCLES,
)
from flap import FlapDetector

log = logging.getLogger(__name__)


def email_fail(body: str, url: str = ALERT_EMAIL_HC_URL) -> None:
    if not url:
        return
    try:
        requests.post(url.rstrip("/") + "/fail", data=body.encode()[:9000], timeout=10)
    except Exception as e:
        log.warning("Email alert (Healthchecks /fail) failed: %s", type(e).__name__)


def email_clear(url: str = ALERT_EMAIL_HC_URL) -> None:
    if not url:
        return
    try:
        requests.get(url, timeout=10)
    except Exception as e:
        log.warning("Email alert (Healthchecks clear) failed: %s", type(e).__name__)


class Observer:
    def __init__(self, notify: Callable[[str, str], None], fetch_api=None, fetch_gate=None,
                 read_throttled=None, read_disk=None, email_fail_fn=email_fail, email_clear_fn=email_clear,
                 poll_cycles: int = HOST_POLL_CYCLES, confirm_polls: int = HOST_CONFIRM_POLLS,
                 self_cycles: int = SELFCHECK_CYCLES):
        self.alerts = AlertManager(notify, email_fail_fn, email_clear_fn, REMINDER_SECONDS)
        self._fetch_api = fetch_api or host_monitor.fetch_via_api
        self._fetch_gate = fetch_gate or host_monitor.fetch_via_gate
        self._read_throttled = read_throttled or selfcheck.read_throttled
        self._read_disk = read_disk or selfcheck.read_disk
        self._poll_cycles, self._confirm, self._self_cycles = poll_cycles, confirm_polls, self_cycles
        self._flap = FlapDetector(FLAP_WINDOW_SECONDS, FLAP_MIN_TRANSITIONS)
        self._streak: dict[str, int] = {}
        self._host_issues: list[Issue] = []
        self._self_issues: list[Issue] = []
        self.host: dict = {"known": False}
        self._extra: dict[str, Issue] = {}   # issues raised by the recovery ladder (hold / withheld power cycle)

    # -- persistence of what is already announced -----------------------------------------------------------------
    def state(self) -> dict:
        return self.alerts.state()

    def load(self, saved: dict, now: float) -> None:
        """Restore announced issues. They are also seeded as still-active (and already confirmed) so the first
        cycles after a restart neither "resolve" them spuriously nor re-announce them; the first real poll
        replaces the seeded list with fresh results."""
        self.alerts.load(saved if isinstance(saved, dict) else {}, now)
        self._host_issues = [Issue(k, st["severity"], st["title"], st["text"], announce_resolved=st["announce"])
                             for k, st in self.alerts.open.items()]
        for key in self.alerts.open:
            self._streak[key] = self._confirm

    def set_extra(self, issue: Issue) -> None:
        self._extra[issue.key] = issue

    def clear_extra(self, key: str | None = None) -> None:
        if key is None:
            self._extra.clear()
        else:
            self._extra.pop(key, None)

    # -- one loop iteration --------------------------------------------------------------------------------------
    def cycle(self, cycle_count: int, now: float, lan_ok: bool, api_ok: bool, travelnet_healthy: bool,
              maintenance: bool, mono: float | None = None) -> None:
        if maintenance:
            return
        self._flap.observe(travelnet_healthy, now)
        if lan_ok and cycle_count % self._poll_cycles == 0:
            self._poll_host(now, api_ok)
        if cycle_count % self._self_cycles == 0:
            self._self_issues = selfcheck.evaluate_self(self._read_throttled(), self._read_disk())
        active = list({i.key: i for i in list(self._host_issues) + list(self._self_issues)
                       + list(self._extra.values())}.values())
        if self._flap.is_flapping():
            active.append(Issue("flapping", "warn", "TravelNet flapping",
                                f"{self._flap.transitions} healthy/unhealthy flips in the last "
                                f"{FLAP_WINDOW_SECONDS // 60} min; it keeps recovering and failing"))
        self.alerts.update(active, now, mono)

    def _poll_host(self, now: float, api_ok: bool) -> None:
        r, source = (self._fetch_api(), "api") if api_ok else (None, "api")
        if r is None:
            r, source = self._fetch_gate(now), "gate"
        self.host = host_monitor.summary(r, now, source)
        if r is None:
            return                     # cannot see the host: the recovery ladder owns that situation
        found = {i.key: i for i in host_monitor.evaluate(r)}
        found_self = host_monitor.clock_skew_seconds(r, now) if source == "api" else None
        # The clock check goes through the same confirmation as the host checks: after a boot the clock is months
        # behind for about 30 s until NTP steps it, which one poll can see but two consecutive polls cannot.
        found.update({i.key: i for i in selfcheck.clock_skew_issue(found_self)})
        for key in list(self._streak):
            if key not in found:
                del self._streak[key]
        for key in found:
            self._streak[key] = self._streak.get(key, 0) + 1
        self._host_issues = [i for k, i in found.items() if self._streak[k] >= self._confirm]
