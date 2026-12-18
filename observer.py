"""
Per-cycle observer: ties host polling, flapping, self-health and alerting together.

`Observer.cycle()` is called once per Watchdog loop iteration and must never raise or block the loop for long
(the caller also wraps it). It only observes and alerts; it takes no recovery action.
Maintenance mode pauses evaluation (nothing new is raised, nothing is resolved or reminded).
"""
import logging
import time
from typing import Callable
from urllib.parse import urlparse

import requests

import crosscheck
import datawatch
import host_monitor
import netwatch
import selfcheck
from alerting import AlertManager, Issue
from config import TRAVELNET_API_URL
from config import (
    ALERT_EMAIL_HC_URL, DATA_POLL_CYCLES, DATA_STALE_HOURS, FLAP_MIN_TRANSITIONS, FLAP_WINDOW_SECONDS, HOST_CONFIRM_POLLS, HOST_POLL_CYCLES,
    REMINDER_SECONDS, SELFCHECK_CYCLES, XCHECK_BACKUP_MAX_HOURS, XCHECK_CONFIRM_PROBES, XCHECK_CONTAINERS, XCHECK_DISK_CRIT_PCT,
    XCHECK_MARGIN_SECONDS, XCHECK_MOUNTS, XCHECK_POLL_CYCLES,
)
from flap import FlapDetector

log = logging.getLogger(__name__)

DATA_PREFIX = "data_gap_"
_DEFAULT_FETCH_DATA = datawatch.fetch_status      # module-level so tests can replace both defaults in one place
_DEFAULT_CHECK_DNS = netwatch.check_dns
_DEFAULT_FETCH_PROBE = crosscheck.fetch_probe
XCHECK_PREFIX = crosscheck.XCHECK_PREFIX
NET_PREFIX = netwatch.NET_PREFIX
NET_DNS_CYCLES = 3        # resolve the public API hostname every N cycles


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
                 read_throttled=None, read_disk=None, fetch_status=None, email_fail_fn=email_fail, email_clear_fn=email_clear,
                 poll_cycles: int = HOST_POLL_CYCLES, confirm_polls: int = HOST_CONFIRM_POLLS,
                 self_cycles: int = SELFCHECK_CYCLES, fetch_data=None, data_cycles: int = DATA_POLL_CYCLES,
                 data_limits: dict | None = None, check_dns=None, dns_host: str | None = None,
                 fetch_probe=None, xcheck_cycles: int = XCHECK_POLL_CYCLES, xcheck: "crosscheck.CrossCheck | None" = None):
        self.alerts = AlertManager(notify, email_fail_fn, email_clear_fn, REMINDER_SECONDS)
        self._fetch_api = fetch_api or host_monitor.fetch_via_api
        self._fetch_gate = fetch_gate or host_monitor.fetch_via_gate
        self._fetch_status = fetch_status or host_monitor.fetch_system_status
        self._read_throttled = read_throttled or selfcheck.read_throttled
        self._read_disk = read_disk or selfcheck.read_disk
        self._poll_cycles, self._confirm, self._self_cycles = poll_cycles, confirm_polls, self_cycles
        self._fetch_data = fetch_data or _DEFAULT_FETCH_DATA
        self._data_cycles = data_cycles
        self._data_limits = data_limits or DATA_STALE_HOURS
        self._data_streak: dict[str, int] = {}
        self._net = netwatch.NetWatch()
        self._net_issues: list[Issue] = []
        self._check_dns = check_dns or _DEFAULT_CHECK_DNS
        self._dns_host = dns_host if dns_host is not None else (urlparse(TRAVELNET_API_URL).hostname or "")
        self._dns_ok: bool | None = None
        self._data_issues: list[Issue] = []
        self.data: dict = {"known": False}
        self._fetch_probe = fetch_probe or _DEFAULT_FETCH_PROBE
        self._xcheck_cycles = xcheck_cycles
        self._xcheck = xcheck or crosscheck.CrossCheck(XCHECK_CONTAINERS, XCHECK_MOUNTS, XCHECK_DISK_CRIT_PCT,
                                                       XCHECK_BACKUP_MAX_HOURS, XCHECK_MARGIN_SECONDS, XCHECK_CONFIRM_PROBES)
        self._x_issues: list[Issue] = []
        self.containers: dict = {"known": False}     # the last probe's running containers, for container_recovery.py
        self.xcheck: dict = {"available": None}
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
        seeded = [Issue(k, st["severity"], st["title"], st["text"], announce_resolved=st["announce"])
                  for k, st in self.alerts.open.items()]
        self._data_issues = [i for i in seeded if i.key.startswith(DATA_PREFIX)]
        self._net_issues = [i for i in seeded if i.key.startswith(NET_PREFIX)]
        self._x_issues = [i for i in seeded if i.key.startswith(XCHECK_PREFIX)]
        self._host_issues = [i for i in seeded if not i.key.startswith((DATA_PREFIX, NET_PREFIX, XCHECK_PREFIX))]
        self._net.prime(i.key for i in self._net_issues)
        self._xcheck.prime(i.key for i in self._x_issues)
        for key in self.alerts.open:
            if key.startswith((NET_PREFIX, XCHECK_PREFIX)):
                continue
            (self._data_streak if key.startswith(DATA_PREFIX) else self._streak)[key] = self._confirm

    def set_extra(self, issue: Issue) -> None:
        self._extra[issue.key] = issue

    def clear_extra(self, key: str | None = None) -> None:
        if key is None:
            self._extra.clear()
        else:
            self._extra.pop(key, None)

    # -- one loop iteration --------------------------------------------------------------------------------------
    def cycle(self, cycle_count: int, now: float, lan_ok: bool, api_ok: bool, travelnet_healthy: bool,
              maintenance: bool, mono: float | None = None, internet_ok: bool | None = None,
              tailscale_ok: bool | None = None) -> None:
        if maintenance:
            return
        self._flap.observe(travelnet_healthy, now)
        if lan_ok and cycle_count % self._poll_cycles == 0:
            self._poll_host(now, api_ok)
        if lan_ok and api_ok and cycle_count % self._data_cycles == 0:
            self._poll_data()
        if lan_ok and cycle_count % self._xcheck_cycles == 0:
            self._poll_xcheck(now)
        if cycle_count % NET_DNS_CYCLES == 0 and internet_ok:
            self._dns_ok = self._check_dns(self._dns_host)[0]
        self._net_issues = self._net.update(bool(internet_ok), lan_ok, tailscale_ok, self._dns_ok)
        if cycle_count % self._self_cycles == 0:
            self._self_issues = selfcheck.evaluate_self(self._read_throttled(), self._read_disk())
        active = list({i.key: i for i in list(self._host_issues) + list(self._self_issues)
                       + list(self._data_issues) + list(self._net_issues) + list(self._x_issues)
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
        if source == "api":            # alert-only: a missing daily heartbeat (needs the API; never blocks the poll)
            try:
                hb = host_monitor.heartbeat_issue(self._fetch_status(), now)
            except Exception:
                hb = None
            if hb:
                found[hb.key] = hb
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

    def _poll_xcheck(self, now: float = 0.0) -> None:
        """Cross-check of the host monitor. Never raises; an unanswered probe changes nothing."""
        try:
            probe = self._fetch_probe()
            if isinstance(probe, dict) and isinstance(probe.get("generated_at"), (int, float)):
                self.containers = {"known": True, "probed_at": float(probe["generated_at"]), "polled_at": now,
                                   "running": probe.get("running")}
            self._x_issues = self._xcheck.update(probe, self.host)
            self.xcheck = dict(self._xcheck.last)
        except Exception as e:
            log.warning("Cross-check failed: %s", type(e).__name__)

    def _poll_data(self) -> None:
        """Data-gap watch. An unreadable answer changes nothing: it neither raises nor resolves a gap."""
        status = self._fetch_data()
        found = {i.key: i for i in datawatch.evaluate(status, self._data_limits)} if status else None
        self.data = datawatch.summary(status, self._data_limits)
        if found is None or not self.data["known"]:
            return
        for key in list(self._data_streak):
            if key not in found:
                del self._data_streak[key]
        for key in found:
            self._data_streak[key] = self._data_streak.get(key, 0) + 1
        self._data_issues = [i for k, i in found.items() if self._data_streak[k] >= self._confirm]
