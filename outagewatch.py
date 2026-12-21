"""
Outage watch: tells an internet outage apart from a power outage, and says so once it is over.

The Watchdog cannot push while the internet is down, so the only useful moment is the recovery. An outage opens after
`confirm_cycles` consecutive cycles with no internet and closes after `close_after` healthy ones; the push then says how
long it lasted and what kind it looked like:
  * "power": this Pi itself rebooted during the outage (its uptime is shorter than the outage), or
  * "possible power": the TravelNet Pi stopped answering on the LAN for part of it (or this Pi's service restarted),
  * "internet only": both Pis stayed up and the LAN was fine throughout.
The open outage is saved as it changes, so a restart in the middle of one carries on. Closed outages are appended to a
small JSON-lines file. Time: no RTC, so durations use the monotonic clock when the outage began in this process.
It only OBSERVES and never raises into the loop. All paths and I/O are injected for tests.
"""
import json
import logging
import os
import tempfile

log = logging.getLogger(__name__)

MAX_PLAUSIBLE_S = 30 * 24 * 3600
REBOOT_UPTIME_S = 300          # a service that started within 5 min of boot means the Pi itself rebooted


def read_uptime() -> float | None:
    try:
        with open("/proc/uptime") as f:
            return float(f.read().split()[0])
    except (OSError, ValueError, IndexError):
        return None


def human(seconds: float | None) -> str:
    if seconds is None:
        return "an unknown time"
    s = int(seconds)
    h, m = s // 3600, (s % 3600) // 60
    return f"{h} h {m} min" if h else f"{max(m, 1)} min"


class OutageWatch:
    def __init__(self, notify, log_path: str, open_path: str, confirm_cycles: int = 3, close_after: int = 2,
                 uptime=read_uptime, max_records: int = 200):
        self.notify, self.log_path, self.open_path = notify, log_path, open_path
        self.confirm_cycles, self.close_after, self.max_records = confirm_cycles, close_after, max_records
        self._uptime = uptime
        self.open: dict | None = None
        self._down = 0
        self._up = 0
        self._first_down: tuple[float, float | None] | None = None      # (wall, mono) of the first failed cycle
        self._first_up: tuple[float, float | None] | None = None
        self._mono_start: float | None = None

    def load(self) -> None:
        try:
            with open(self.open_path) as f:
                data = json.load(f)
        except (OSError, ValueError):
            return
        if isinstance(data, dict) and isinstance(data.get("start"), (int, float)):
            up = self._uptime()
            data["watchdog_restarted"] = True
            if up is not None and up < REBOOT_UPTIME_S:
                data["watchdog_rebooted"] = True
            self.open = data

    def observe(self, now: float, mono: float | None, internet_ok: bool, lan_ok: bool, maintenance: bool = False) -> None:
        try:
            self._observe(now, mono, internet_ok, lan_ok, maintenance)
        except Exception as e:
            log.warning("Outage watch error: %s: %s", type(e).__name__, e)

    def _observe(self, now, mono, internet_ok, lan_ok, maintenance) -> None:
        if not internet_ok:
            self._up, self._first_up = 0, None
            self._down += 1
            if self._first_down is None:
                self._first_down = (now, mono)
            if self.open is None and self._down >= self.confirm_cycles:
                self.open = {"start": self._first_down[0], "lan_lost": False, "maintenance": False}
                self._mono_start = self._first_down[1]
                self._save()
            if self.open is not None:
                changed = False
                if not lan_ok and not self.open["lan_lost"]:
                    self.open["lan_lost"], changed = True, True
                if maintenance and not self.open["maintenance"]:
                    self.open["maintenance"], changed = True, True
                if changed:
                    self._save()
            return
        self._down, self._first_down = 0, None
        if self.open is None:
            return
        if self._up == 0:
            self._first_up = (now, mono)
        self._up += 1
        if self._up >= self.close_after:
            self._close()

    def _close(self) -> None:
        inc = self.open
        end_wall, end_mono = self._first_up
        wall = end_wall - inc["start"]
        duration = (end_mono - self._mono_start) if (self._mono_start is not None and end_mono is not None) else wall
        if not (0 <= duration <= MAX_PLAUSIBLE_S):
            duration = None
        up = self._uptime()
        rebooted = bool(inc.get("watchdog_rebooted")) or (up is not None and duration is not None and up < duration)
        if rebooted:
            kind = "power"
        elif inc["lan_lost"] or inc.get("watchdog_restarted"):
            kind = "possible_power"
        else:
            kind = "internet_only"
        inc.update(end=end_wall, duration_s=None if duration is None else int(duration), kind=kind)
        self._append(inc)
        self.open, self._mono_start, self._up, self._first_up = None, None, 0, None
        try:
            os.unlink(self.open_path)
        except OSError:
            pass
        self._push(kind, duration)

    def _push(self, kind: str, duration: float | None) -> None:
        text = {
            "internet_only": "Internet outage over, internet only. The Watchdog Pi stayed up and the LAN never dropped, "
                             "so this was the ISP or router upstream, not a power cut.",
            "possible_power": "Internet outage over. The TravelNet Pi stopped answering on the LAN for part of it or the "
                              "Watchdog restarted, so power or the router may have gone too. Check the incident history.",
            "power": "Internet outage over. The Watchdog Pi rebooted during it, so this was a power cut.",
        }[kind]
        try:
            self.notify("🌐 Internet is back", f"Down for {human(duration)}. {text}")
        except Exception as e:
            log.warning("Outage push failed: %s", type(e).__name__)

    def _save(self) -> None:
        try:
            fd, tmp = tempfile.mkstemp(prefix=".outage-", dir=os.path.dirname(self.open_path) or ".")
            with os.fdopen(fd, "w") as f:
                json.dump(self.open, f)
            os.replace(tmp, self.open_path)
        except OSError as e:
            log.warning("Could not save the open outage: %s", type(e).__name__)

    def _append(self, record: dict) -> None:
        try:
            try:
                with open(self.log_path) as f:
                    lines = [ln.rstrip("\n") for ln in f if ln.strip()]
            except OSError:
                lines = []
            lines = (lines + [json.dumps(record)])[-self.max_records:]
            fd, tmp = tempfile.mkstemp(prefix=".outages-", dir=os.path.dirname(self.log_path) or ".")
            with os.fdopen(fd, "w") as f:
                f.write("\n".join(lines) + "\n")
            os.replace(tmp, self.log_path)
        except OSError as e:
            log.warning("Could not write the outage history: %s", type(e).__name__)
