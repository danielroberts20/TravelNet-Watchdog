"""
Approve-from-phone: the Watchdog proposes an action it will not take on its own, and a person approves it with one tap.

A proposal is one named action on one target, with an expiry. Approving needs the proposal's own signature, a keyed hash
of its id, action, target and expiry, so:
  * the admin token never leaves the Watchdog (the phone only ever holds a link for one action);
  * a link works once, for 30 minutes, for exactly the action it names; it cannot be reused or edited;
  * a wrong signature is refused, and a few of them kill the proposal.
The HTTP route only RECORDS the approval; the main loop runs approved actions on its next cycle, so they never overlap
the ladder's own gate calls in code (and the gate's lock serialises them on the main Pi).

Only the actions in ALLOWED can ever be proposed. Power cycle is deliberately not one: it stays a manual press on the
status page. Pure: no network or clock of its own, so every rule is unit-tested.
"""
import hashlib
import hmac
import secrets
import threading
from dataclasses import dataclass, field

RESTART_CONTAINER, RESTART_STACK, REBOOT_GRACEFUL, SELFTEST = "restart_container", "restart_stack", "reboot_graceful", "selftest"
ALLOWED = (RESTART_CONTAINER, RESTART_STACK, REBOOT_GRACEFUL, SELFTEST)
MAX_BAD_ATTEMPTS = 5


@dataclass
class Proposal:
    id: str
    action: str
    target: str
    reason: str
    created: float
    expires: float
    status: str = "pending"            # pending -> approved -> done | pending -> expired | dead
    bad: int = 0
    announced: bool = False             # has the push for it been sent?
    lines: list = field(default_factory=list)

    def label(self) -> str:
        return {RESTART_CONTAINER: f"restart container {self.target}", RESTART_STACK: "restart the Docker stack",
                REBOOT_GRACEFUL: "gracefully reboot the main Pi", SELFTEST: "run a harmless self-test (gate ping)"}[self.action]


def derive_key(admin_token: str) -> bytes:
    """A key for approval signatures, derived (not equal to) the admin token, so the token itself is never used as a link secret."""
    return hashlib.sha256(b"watchdog-approval-v1|" + admin_token.encode()).digest()


class ApprovalStore:
    def __init__(self, key: bytes | None, ttl_s: float = 1800, repropose_after_s: float = 6 * 3600, max_pending: int = 5):
        self._key, self.ttl_s, self.repropose_after_s, self.max_pending = key, ttl_s, repropose_after_s, max_pending
        self._items: dict[str, Proposal] = {}
        self._last_proposed: dict[tuple, float] = {}
        self._lock = threading.Lock()

    @property
    def enabled(self) -> bool:
        return bool(self._key)

    def sign(self, p: Proposal) -> str:
        msg = f"{p.id}|{p.action}|{p.target}|{int(p.expires)}".encode()
        return hmac.new(self._key, msg, hashlib.sha256).hexdigest()[:32]

    def propose(self, action: str, target: str, reason: str, now: float) -> Proposal | None:
        """A new pending proposal, or None: not enabled, not an allowed action, already pending, proposed recently, or too many open."""
        if not self.enabled or action not in ALLOWED:
            return None
        with self._lock:
            self._expire_locked(now)
            key = (action, target)
            if any(p.status in ("pending", "approved") and (p.action, p.target) == key for p in self._items.values()):
                return None
            if key != (SELFTEST, "") and now - self._last_proposed.get(key, -1e18) < self.repropose_after_s:
                return None
            if sum(1 for p in self._items.values() if p.status == "pending") >= self.max_pending:
                return None
            p = Proposal(secrets.token_hex(6), action, target, reason, now, now + self.ttl_s)
            self._items[p.id] = p
            self._last_proposed[key] = now
            return p

    def approve(self, pid: str, sig: str, now: float) -> tuple[int, str]:
        """(status code, message). 200 only for the first valid approval of a live proposal."""
        with self._lock:
            p = self._items.get(pid)
            if p is None or not self.enabled:
                return 404, "unknown proposal"
            self._expire_locked(now)
            if p.status in ("expired", "dead"):
                return 410, "expired"
            if p.status != "pending":
                return 410, "already used"
            if not hmac.compare_digest(sig.encode(), self.sign(p).encode()):
                p.bad += 1
                if p.bad >= MAX_BAD_ATTEMPTS:
                    p.status = "dead"
                return 403, "bad signature"
            p.status = "approved"
            return 200, f"approved: {p.label()}"

    def take_unannounced(self, now: float) -> list[Proposal]:
        """Pending proposals nobody has been told about yet (for example one made by the test route), marked as announced."""
        with self._lock:
            self._expire_locked(now)
            out = [p for p in self._items.values() if p.status == "pending" and not p.announced]
            for p in out:
                p.announced = True
            return out

    def take_approved(self, now: float) -> list[Proposal]:
        with self._lock:
            out = [p for p in self._items.values() if p.status == "approved"]
            for p in out:
                p.status = "done"
            return out

    def expire(self, now: float) -> list[Proposal]:
        with self._lock:
            return self._expire_locked(now)

    def _expire_locked(self, now: float) -> list[Proposal]:
        gone = [p for p in self._items.values() if p.status == "pending" and now >= p.expires]
        for p in gone:
            p.status = "expired"
        for pid in [k for k, p in self._items.items() if p.status in ("done", "expired", "dead") and now - p.expires > 3600]:
            del self._items[pid]
        return gone

    def status(self, now: float) -> list[dict]:
        with self._lock:
            return [{"id": p.id, "action": p.action, "target": p.target, "status": p.status,
                     "expires_in_s": int(max(0, p.expires - now))} for p in self._items.values()]


# One store for the process: the HTTP route (server.py) and the main loop (watchdog.py) both use it.
STORE = ApprovalStore(None)


def configure(admin_token: str, ttl_s: float = 1800) -> ApprovalStore:
    global STORE
    STORE = ApprovalStore(derive_key(admin_token) if admin_token else None, ttl_s)
    return STORE
