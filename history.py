"""
Check history for the admin page: when each signal changed between healthy and failing, plus a short in-memory
series of the TravelNet host's load and memory. Pure bookkeeping: it only OBSERVES, never raises into the loop and
takes no action. All paths are injected for tests.

Why transitions and not one row per cycle: a row per cycle is ~1,400 writes a day to an SD card. Changes are rare,
so each is appended as one small JSON line; the page rebuilds the strips and the uptime figure from them.
Time: the Pi has no RTC, so wall time can be wrong right after a boot; events are only trimmed while the clock
looks sane, and a "_start" marker records every Watchdog start so a gap in the record is visible.
"""
import json
import logging
import os
import tempfile
import threading
from collections import deque

log = logging.getLogger(__name__)

SIGNALS = ("internet", "lan", "tailscale", "api", "shelly", "cloudflare", "prefect", "ssh_tailscale", "ssh_lan")
MAX_EVENTS = 5000
MAX_HOURS = 14 * 24


class History:
    def __init__(self, path: str | None, retention_s: float = MAX_HOURS * 3600, series_len: int = 360,
                 sample_s: float = 55.0):
        self.path = path
        self.retention_s, self.sample_s = retention_s, sample_s
        self._events: list[dict] = []
        self._last: dict[str, bool] = {}
        self._series: deque = deque(maxlen=series_len)
        self._lock = threading.Lock()

    # -- restore -------------------------------------------------------------------------------------------------
    def load(self, now: float) -> None:
        events = []
        try:
            with open(self.path) as f:
                for line in f:
                    try:
                        e = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(e, dict) and isinstance(e.get("t"), (int, float)) and isinstance(e.get("s"), str):
                        events.append(e)
        except (OSError, TypeError):
            pass
        newest = max((e["t"] for e in events), default=0)
        if now >= newest - 3600:                                        # the clock is not behind the record: safe to trim
            events = [e for e in events if now - e["t"] <= self.retention_s]
        events = events[-MAX_EVENTS:]
        with self._lock:
            self._events = events
            self._last = {}
            for e in events:
                if e["s"] in SIGNALS and isinstance(e.get("ok"), bool):
                    self._last[e["s"]] = e["ok"]
            self._record({"t": now, "s": "_start"})
            self._rewrite()

    # -- one loop cycle ------------------------------------------------------------------------------------------
    def observe(self, now: float, signals: dict, host: dict | None = None) -> None:
        try:
            with self._lock:
                for k in SIGNALS:
                    v = signals.get(k)
                    if isinstance(v, bool) and self._last.get(k) is not v:
                        self._last[k] = v
                        self._record({"t": now, "s": k, "ok": v}, append=True)
                m = (host or {}).get("metrics") or {}
                if m and (not self._series or now - self._series[-1][0] >= self.sample_s):
                    cpus = m.get("cpus") or 0
                    load = m.get("load1")
                    self._series.append([now, round(100.0 * load / cpus, 1) if load is not None and cpus else None,
                                         m.get("mem_pct")])
        except Exception as e:                       # the loop must survive anything here
            log.warning("History error: %s: %s", type(e).__name__, e)

    def _record(self, event: dict, append: bool = False) -> None:
        self._events.append(event)
        if len(self._events) > MAX_EVENTS:
            del self._events[:len(self._events) - MAX_EVENTS]
        if append and self.path:
            try:
                with open(self.path, "a") as f:
                    f.write(json.dumps(event) + "\n")
            except OSError as e:
                log.warning("Could not write the check history: %s", type(e).__name__)

    def _rewrite(self) -> None:
        if not self.path:
            return
        try:
            directory = os.path.dirname(self.path) or "."
            fd, tmp = tempfile.mkstemp(prefix=".history-", dir=directory)
            try:
                with os.fdopen(fd, "w") as f:
                    f.write("".join(json.dumps(e) + "\n" for e in self._events))
                os.replace(tmp, self.path)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
        except OSError as e:
            log.warning("Could not save the check history: %s", type(e).__name__)

    # -- read side -----------------------------------------------------------------------------------------------
    def view(self, now: float, hours: float = 24) -> dict:
        """The events inside the window, plus (per signal) the last event before it so the state at the start is known."""
        hours = max(1.0, min(float(hours), MAX_HOURS))
        start = now - hours * 3600
        with self._lock:
            inside = [dict(e) for e in self._events if e["t"] >= start]
            carry = {}
            for e in self._events:
                if e["t"] < start and e["s"] in SIGNALS:
                    carry[e["s"]] = dict(e)
            series = [list(r) for r in self._series if r[0] >= start]
        return {"now": now, "start": start, "hours": hours,
                "events": sorted(list(carry.values()) + inside, key=lambda e: e["t"]),
                "series": {"t": [r[0] for r in series], "load_pct": [r[1] for r in series], "mem_pct": [r[2] for r in series]}}


# One history for the process: the main loop records, the HTTP route (server.py) reads.
HISTORY = History(None)


def configure(path: str | None) -> History:
    global HISTORY
    HISTORY = History(path)
    return HISTORY
