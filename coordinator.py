"""
One recovery coordinator: a shared ledger of every action that changes the main Pi, plus the few cross-actor rules.

Who acts on the main Pi: the escalation ladder, per-container recovery, actions approved from the phone, and the owner's
manual buttons (all four live in this process), on top of Docker's restart policy and the root host monitor (outside it).
Each of them used to track only its own cooldown, so a manual restart did not slow the ladder and a ladder reboot did not
stop container recovery from restarting a container that was still coming back.

The rules (kept small on purpose; the ladder's own rungs, thresholds and cooldowns are unchanged):
  1. One action at a time: while one is in flight, an automatic action waits for the next cycle and a manual one is refused.
  2. Settling: after an action the host needs time to come back (container 2 min, API 2, stack 3, reboot 5, power cycle 5).
     During it, per-container recovery does not act, and the ladder does not repeat a rung that is no heavier than what
     someone else just did. Escalating to a heavier rung is never blocked: if the lighter fix did not work, move on.
  3. The ladder is told about actions it did not take (the owner's, the phone's) so its own cooldown starts from them.
A person's own action (the manual buttons, a phone approval) is never refused because of settling, only recorded.

Pure and thread-safe; it never runs an action itself. `mode` ("shadow" by default) decides whether a "defer" is enforced:
in shadow the verdict is only counted and logged and everything proceeds exactly as before.
"""
import threading
from collections import deque
from dataclasses import dataclass

RESTART_CONTAINER, RESTART_API, RESTART_STACK, REBOOT, POWER_CYCLE = (
    "restart_container", "restart_api", "restart_stack", "reboot", "power_cycle")
RANK = {RESTART_CONTAINER: 1, RESTART_API: 2, RESTART_STACK: 3, REBOOT: 4, POWER_CYCLE: 5}
SETTLE_S = {1: 120, 2: 120, 3: 180, 4: 300, 5: 300}
STALE_INFLIGHT_S = 900.0                    # an action that never reported back is not allowed to block forever
AUTOMATIC = ("ladder", "container")


@dataclass
class Entry:
    actor: str                  # ladder | container | approved | manual
    action: str
    target: str
    started: float
    finished: float | None = None
    ok: bool | None = None
    seen_by_loop: bool = False


@dataclass(frozen=True)
class Verdict:
    allow: bool
    why: str = ""


class Coordinator:
    def __init__(self, size: int = 20):
        self._lock = threading.Lock()
        self._entries: deque[Entry] = deque(maxlen=size)
        self._inflight: Entry | None = None
        self.counts = {"deferred": 0, "would_defer": 0}
        self.last_deferred: dict = {}

    # ---- recording ----
    def begin(self, actor: str, action: str, target: str, now: float) -> Entry:
        with self._lock:
            e = Entry(actor, action, target, now)
            self._inflight = e
            return e

    def end(self, e: Entry, ok: bool, now: float) -> None:
        with self._lock:
            e.finished, e.ok = now, bool(ok)
            self._entries.append(e)
            if self._inflight is e:
                self._inflight = None

    def record(self, actor: str, action: str, target: str, ok: bool, now: float) -> None:
        """An action the caller already ran (it was not wrapped in begin/end)."""
        self.end(self.begin(actor, action, target, now), ok, now)

    # ---- reading ----
    def running(self, now: float) -> Entry | None:
        with self._lock:
            e = self._inflight
            return e if e and now - e.started < STALE_INFLIGHT_S else None

    def _last(self) -> Entry | None:
        for e in reversed(self._entries):
            if e.finished is not None:
                return e
        return None

    def settling(self, now: float) -> tuple[Entry | None, float]:
        """(the action the host is still settling from, seconds left); (None, 0) when settled."""
        with self._lock:
            e = self._last()
            if e is None:
                return None, 0.0
            left = e.finished + SETTLE_S[RANK[e.action]] - now
            return (e, left) if left > 0 else (None, 0.0)

    def take_foreign(self) -> list[Entry]:
        """Finished actions by someone other than the ladder, not yet passed to the loop (to start the ladder's cooldown)."""
        with self._lock:
            out = [e for e in self._entries if e.actor != "ladder" and not e.seen_by_loop and e.finished is not None]
            for e in out:
                e.seen_by_loop = True
            return out

    # ---- the rules ----
    def check(self, actor: str, action: str, target: str, now: float) -> Verdict:
        r = self.running(now)
        if r is not None:
            return Verdict(False, f"{r.actor}'s {r.action.replace('_', ' ')} is still running")
        if actor not in AUTOMATIC:
            return Verdict(True)                          # a person's action is never held up by settling
        last, left = self.settling(now)
        if last is None:
            return Verdict(True)
        if actor == "container" and RANK[last.action] >= RANK[RESTART_STACK]:
            return Verdict(False, f"the host is settling after {last.actor}'s {last.action.replace('_', ' ')} ({int(left)} s left)")
        if actor == "ladder" and last.actor != "ladder" and RANK[action] <= RANK[last.action]:
            return Verdict(False, f"{last.actor} just did {last.action.replace('_', ' ')} ({int(left)} s left to settle); "
                                  "the ladder waits unless it needs a heavier rung")
        return Verdict(True)

    def gate(self, actor: str, action: str, target: str, now: float, mode: str, log=None) -> bool:
        """True if the caller should go ahead. In shadow a defer is counted and logged but never enforced."""
        v = self.check(actor, action, target, now)
        if v.allow:
            return True
        key = "deferred" if mode == "live" else "would_defer"
        with self._lock:
            self.counts[key] += 1
            self.last_deferred = {"actor": actor, "action": action, "target": target, "why": v.why, "at": now, "enforced": mode == "live"}
        if log:
            log(f"Coordinator {'deferred' if mode == 'live' else 'SHADOW: would defer'} {actor} {action} {target}: {v.why}")
        return mode != "live"

    def view(self, now: float, mode: str) -> dict:
        r = self.running(now)
        last, left = self.settling(now)
        with self._lock:
            recent = [{"actor": e.actor, "action": e.action, "target": e.target, "ok": e.ok,
                       "ago_s": int(now - e.finished)} for e in list(self._entries)[-8:]]
            return {"mode": mode, "in_flight": ({"actor": r.actor, "action": r.action, "target": r.target} if r else None),
                    "settling": ({"after": f"{last.actor} {last.action}", "seconds_left": int(left)} if last else None),
                    "counts": dict(self.counts), "last_deferred": dict(self.last_deferred), "recent": recent}


COORD = Coordinator()


def reset() -> Coordinator:
    global COORD
    COORD = Coordinator()
    return COORD
