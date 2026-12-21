"""
Connectivity log: a small local record of whether the router and the public internet answer, so an outage can be
dated to the minute and told apart (router gone vs upstream gone) after the fact.

Each Watchdog cycle (about a minute) tests the router (the default gateway) and 1.1.1.1. To spare the SD card, a line
is written only when the pair of results changes, plus one "ok"/state line an hour so a quiet stretch is visibly
continuous, plus a "_start" marker for every Watchdog start. Lines are JSON: {"t", "router", "internet", "why"}.
Time: no RTC, so wall time can be wrong right after boot; each line also carries the uptime-independent monotonic
reading "m" so durations can be rebuilt. It only OBSERVES and never raises into the loop; the file is trimmed to the
newest `max_lines`. All I/O is injected for tests.
"""
import json
import logging
import os
import subprocess
import tempfile

log = logging.getLogger(__name__)

HEARTBEAT_S = 3600


def default_gateway(run=subprocess.run) -> str | None:
    """The default route's gateway from `ip route`, or None."""
    try:
        out = run(["ip", "route", "show", "default"], capture_output=True, text=True, timeout=5).stdout
        parts = out.split()
        return parts[parts.index("via") + 1] if "via" in parts else None
    except Exception:
        return None


def ping_ok(host: str | None, run=subprocess.run) -> bool:
    if not host:
        return False
    try:
        return run(["ping", "-c", "2", "-W", "2", host], capture_output=True, timeout=10).returncode == 0
    except Exception:
        return False


def classify(router: bool, internet: bool) -> str:
    if router and internet:
        return "ok"
    if router:
        return "upstream down (router answers, internet does not)"
    return "router not answering" if internet is False else "router not answering but internet is (odd)"


class ConnLog:
    def __init__(self, path: str, max_lines: int = 5000):
        self.path, self.max_lines = path, max_lines
        self._last: tuple[bool, bool] | None = None
        self._last_write = 0.0
        self._started = False

    def observe(self, now: float, mono: float | None, router_ok: bool, internet_ok: bool) -> None:
        try:
            self._observe(now, mono, bool(router_ok), bool(internet_ok))
        except Exception as e:
            log.warning("Connectivity log error: %s: %s", type(e).__name__, e)

    def _observe(self, now, mono, router, internet) -> None:
        lines = []
        if not self._started:
            self._started = True
            lines.append({"t": now, "m": mono, "event": "_start"})
        cur = (router, internet)
        if cur != self._last or (mono is not None and mono - self._last_write >= HEARTBEAT_S) or \
                (mono is None and now - self._last_write >= HEARTBEAT_S):
            lines.append({"t": now, "m": mono, "router": router, "internet": internet, "why": classify(router, internet),
                          "event": "change" if cur != self._last else "hourly"})
            self._last = cur
            self._last_write = mono if mono is not None else now
        if lines:
            self._append(lines)

    def _append(self, records: list[dict]) -> None:
        try:
            try:
                with open(self.path) as f:
                    existing = [ln.rstrip("\n") for ln in f if ln.strip()]
            except OSError:
                existing = []
            if len(existing) + len(records) <= self.max_lines:
                with open(self.path, "a") as f:             # the common case: a cheap append
                    f.write("".join(json.dumps(r) + "\n" for r in records))
                return
            merged = (existing + [json.dumps(r) for r in records])[-self.max_lines:]
            fd, tmp = tempfile.mkstemp(prefix=".connlog-", dir=os.path.dirname(self.path) or ".")
            with os.fdopen(fd, "w") as f:
                f.write("\n".join(merged) + "\n")
            os.replace(tmp, self.path)
        except OSError as e:
            log.warning("Could not write the connectivity log: %s", type(e).__name__)

    def recent(self, n: int = 20) -> list[dict]:
        try:
            with open(self.path) as f:
                rows = [ln for ln in f if ln.strip()][-n:]
        except OSError:
            return []
        out = []
        for ln in rows:
            try:
                out.append(json.loads(ln))
            except ValueError:
                pass
        return out
