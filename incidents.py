"""
Incident history: a small local record of every outage (start, end, which signals failed, what the Watchdog did,
how long it took), so recurring problems are visible without reading logs.

An incident opens on the first unhealthy cycle outside maintenance mode and closes after `close_after` consecutive
healthy cycles. Maintenance cycles count as neither: planned work neither opens an incident nor closes one.
Closed incidents are appended to a JSON-lines file (trimmed to the newest `max_records`); the open one is saved
atomically as it changes, so a Watchdog restart in the middle of an outage carries on the same incident.

Time: the Pi has no RTC and its wall clock can jump after a boot. Durations come from the monotonic clock when the
incident started in this process; otherwise from wall time, marked `restarted`, and dropped if implausible.
It only OBSERVES: it never raises into the loop and takes no action. All paths are injected for tests.
"""
import json
import logging
import os
import tempfile

log = logging.getLogger(__name__)

SIGNALS = ("internet", "lan", "api", "ssh", "prefect", "tailscale", "cloudflare", "shelly")
MAX_PLAUSIBLE_S = 30 * 24 * 3600
CLOCK_SUSPECT_S = 120


class IncidentLog:
    def __init__(self, log_path: str, open_path: str, close_after: int = 2, max_records: int = 300):
        self.log_path, self.open_path = log_path, open_path
        self.close_after, self.max_records = close_after, max_records
        self.open: dict | None = None
        self._mono_start: float | None = None
        self._healthy_streak = 0
        self._first_healthy_at: float | None = None
        self._first_healthy_mono: float | None = None
        self._dirty = False
        self._last_manual_start = 0.0

    # -- restore after a restart -----------------------------------------------------------------------------------
    def load(self) -> None:
        try:
            with open(self.open_path) as f:
                data = json.load(f)
            if isinstance(data, dict) and isinstance(data.get("start"), (int, float)):
                data["restarted"] = True
                self.open = data
        except (OSError, ValueError):
            self.open = None

    # -- one loop cycle ----------------------------------------------------------------------------------------------
    def observe(self, now: float, healthy: bool, maintenance: bool, signals: dict, action: str | None = None,
                failures: int = 0, host: dict | None = None, manual: dict | None = None,
                mono: float | None = None) -> None:
        try:
            self._observe(now, healthy, maintenance, signals, action, failures, host, manual, mono)
        except Exception as e:                       # the loop must survive anything here
            log.warning("Incident log error: %s: %s", type(e).__name__, e)

    def _observe(self, now, healthy, maintenance, signals, action, failures, host, manual, mono) -> None:
        signals = signals or {}
        if maintenance:
            return
        if not healthy:
            self._healthy_streak = 0
            self._first_healthy_at = self._first_healthy_mono = None
            if self.open is None:
                self.open = {"start": now, "signals": [], "actions": [], "max_failures": 0, "host": []}
                self._mono_start = mono
                self._dirty = True
            inc = self.open
            failing = [k for k in SIGNALS if signals.get(k) is False]
            for k in failing:
                if k not in inc["signals"]:
                    inc["signals"].append(k)
                    self._dirty = True
            if failures > inc["max_failures"]:
                inc["max_failures"] = failures
                self._dirty = True
            for flag in ("storage_trouble", "overloaded"):
                if host and host.get(flag) and flag not in inc["host"]:
                    inc["host"].append(flag)
                    self._dirty = True
            if action:
                inc["actions"].append({"at": now, "action": action})
                self._dirty = True
            if manual and manual.get("name") and (manual.get("started_at") or 0) > self._last_manual_start:
                self._last_manual_start = manual["started_at"]
                inc["actions"].append({"at": manual["started_at"], "action": f"manual: {manual['name']}"})
                self._dirty = True
            if self._dirty:
                self._save_open()
            return
        # healthy
        self._last_manual_start = max(self._last_manual_start, (manual or {}).get("started_at") or 0)
        if self.open is None:
            return
        if self._healthy_streak == 0:
            self._first_healthy_at, self._first_healthy_mono = now, mono
        self._healthy_streak += 1
        if self._healthy_streak >= self.close_after:
            self._close()

    # -- storage -------------------------------------------------------------------------------------------------------
    def _close(self) -> None:
        inc = self.open
        end = self._first_healthy_at if self._first_healthy_at is not None else inc["start"]
        wall = end - inc["start"]
        if self._mono_start is not None and self._first_healthy_mono is not None:
            duration = self._first_healthy_mono - self._mono_start
            inc["clock_suspect"] = abs(duration - wall) > CLOCK_SUSPECT_S
        else:
            duration = wall
        inc["end"] = end
        inc["duration_s"] = int(duration) if 0 <= duration <= MAX_PLAUSIBLE_S else None
        self._append(inc)
        self.open, self._mono_start, self._healthy_streak = None, None, 0
        self._first_healthy_at = self._first_healthy_mono = None
        try:
            os.unlink(self.open_path)
        except OSError:
            pass

    def _save_open(self) -> None:
        try:
            directory = os.path.dirname(self.open_path) or "."
            fd, tmp = tempfile.mkstemp(prefix=".incident-", dir=directory)
            try:
                with os.fdopen(fd, "w") as f:
                    json.dump(self.open, f)
                os.replace(tmp, self.open_path)
                self._dirty = False
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
        except OSError as e:
            log.warning("Could not save the open incident: %s", type(e).__name__)

    def _append(self, record: dict) -> None:
        try:
            lines = self._read_lines()
            lines.append(json.dumps(record))
            lines = lines[-self.max_records:]
            directory = os.path.dirname(self.log_path) or "."
            fd, tmp = tempfile.mkstemp(prefix=".incidents-", dir=directory)
            try:
                with os.fdopen(fd, "w") as f:
                    f.write("\n".join(lines) + "\n")
                os.replace(tmp, self.log_path)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
        except OSError as e:
            log.warning("Could not write the incident history: %s", type(e).__name__)

    def _read_lines(self) -> list[str]:
        try:
            with open(self.log_path) as f:
                return [ln.rstrip("\n") for ln in f if ln.strip()]
        except OSError:
            return []

    # -- read side -------------------------------------------------------------------------------------------------------
    def recent(self, n: int = 10) -> list[dict]:
        out = []
        for ln in self._read_lines()[-n:]:
            try:
                out.append(json.loads(ln))
            except ValueError:
                continue
        return out[::-1]                  # newest first

    def status(self, n: int = 10) -> dict:
        """What the status page may show: the open incident (if any) and the newest closed ones."""
        return {"open": dict(self.open) if self.open else None, "recent": self.recent(n)}
