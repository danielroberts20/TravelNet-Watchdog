"""
Per-container recovery: bring back ONE container that is down while the rest of TravelNet is fine.

The API-down ladder (ladder.py) owns "TravelNet is not answering". Nothing owned "Trevor / Constellation / the
Prefect worker is down but the API is up": Docker's own restart policy and the root host monitor try, and if both fail
the owner finds out from an alert. This module is the third, patient actor, and its rules exist so that the three do not
fight over one container:

  * GRACE. A container must have been seen down on the probe for `grace_s` (default 15 min) first. That is longer
    than the host monitor's cron interval, so Docker's restart policy and the monitor always get their go first.
  * ONE OWNER AT A TIME. It acts only while TravelNet is healthy and maintenance mode is off. When the API is down the
    ladder owns recovery; the two never act in the same cycle.
  * HOLD AND VETO. A fresh host report that says "overloaded" or "storage trouble" holds it: restarting containers on
    a thrashing or full host makes things worse.
  * BUDGET. At most `budget_n` restarts per container per `window_s` (default 2 per 6 h) with a cooldown between them.
    When the budget is spent it stops and raises "keeps failing": a restart loop needs a person.
  * ONE QUESTION, ONE ANSWER. Only the gate's `restart-container <name>` runs, and the gate's own lock serialises it
    with every other gate action.
  * SHADOW FIRST. Until `CONTAINER_RECOVERY=live` (and `ACTION_MODE=live`) it only logs and pushes what it WOULD do.

Pure: all I/O (the probe, the gate call, pushes) is done by the caller, so every rule is unit-tested.
"""
from dataclasses import dataclass

NONE, RESTART = "none", "restart"


@dataclass(frozen=True)
class Verdict:
    container: str
    action: str = NONE
    why: str = ""
    down_for: float = 0.0           # seconds the probe has seen it down (server clock)
    since: float = 0.0              # when the probe first saw it down: identifies the episode
    exhausted: bool = False         # budget spent: a person is needed


class ContainerRecovery:
    def __init__(self, names, grace_s: float = 900, cooldown_s: float = 1200, budget_n: int = 2,
                 window_s: float = 6 * 3600, max_view_age_s: float = 1200):
        self.names = list(names)
        self.grace_s, self.cooldown_s, self.budget_n, self.window_s = grace_s, cooldown_s, budget_n, window_s
        self.max_view_age_s = max_view_age_s
        self._down_since: dict[str, float] = {}
        self._history: dict[str, list[float]] = {}      # restarts that really ran, by the Watchdog's clock
        self.last: dict = {}

    # -- persistence: the budget must survive a restart, or a restart loop would reset its own limit -----------------
    def state(self) -> dict:
        return {"history": {k: list(v) for k, v in self._history.items() if v}}

    def load(self, saved, now: float) -> None:
        hist = saved.get("history") if isinstance(saved, dict) else None
        self._history = {}
        for name, times in (hist or {}).items():
            if name in self.names and isinstance(times, list):
                ok = [float(t) for t in times if isinstance(t, (int, float))]
                # a time in the future means the clock was wrong at boot: treat it as "now", not "never"
                self._history[name] = [min(t, now) for t in ok][-self.budget_n * 2:]

    def record(self, name: str, now: float) -> None:
        self._history.setdefault(name, []).append(now)
        self._history[name] = self._history[name][-self.budget_n * 2:]

    # -- the rules -------------------------------------------------------------------------------------------------
    def evaluate(self, now: float, view: dict | None, healthy: bool, maintenance: bool,
                 overloaded: bool = False, storage_trouble: bool = False) -> list[Verdict]:
        """`view` is the observer's last probe: {"probed_at" (server clock), "polled_at" (ours), "running": [..]|None}."""
        running = (view or {}).get("running")
        usable = (isinstance(running, list) and isinstance(view.get("probed_at"), (int, float))
                  and now - float(view.get("polled_at", 0)) <= self.max_view_age_s)
        out: list[Verdict] = []
        status = {}
        for name in self.names:
            if not usable:
                out.append(Verdict(name, why="no recent probe"))      # unknown: keep what we knew, do nothing
                continue
            if name in running:
                self._down_since.pop(name, None)
                out.append(Verdict(name, why="running"))
                continue
            since = self._down_since.setdefault(name, float(view["probed_at"]))
            down_for = max(0.0, float(view["probed_at"]) - since)
            status[name] = {"down_for_s": int(down_for)}
            v = dict(container=name, down_for=down_for, since=since)
            if down_for < self.grace_s:
                out.append(Verdict(**v, why=f"waiting: Docker and the host monitor get {int(self.grace_s // 60)} min first"))
                continue
            recent = [t for t in self._history.get(name, []) if 0 <= now - t < self.window_s]
            if len(recent) >= self.budget_n:
                out.append(Verdict(**v, exhausted=True,
                                   why=f"{len(recent)} restarts in the last {int(self.window_s // 3600)} h did not keep it up"))
                continue
            if not healthy:
                out.append(Verdict(**v, why="TravelNet is not healthy: the recovery ladder owns this"))
                continue
            if maintenance:
                out.append(Verdict(**v, why="maintenance mode"))
                continue
            if overloaded:
                out.append(Verdict(**v, why="host overloaded: a restart would add load"))
                continue
            if storage_trouble:
                out.append(Verdict(**v, why="storage trouble: not restarting containers on a failing disk"))
                continue
            if recent and now - max(recent) < self.cooldown_s:
                out.append(Verdict(**v, why="cooling down after the last restart"))
                continue
            out.append(Verdict(**v, action=RESTART, why=f"down for {int(down_for // 60)} min"))
        self.last = {"tracking": status, "restarts": {k: len(v) for k, v in self._history.items() if v}}
        return out
