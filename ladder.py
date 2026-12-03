"""
The escalation ladder as pure functions.

`decide()` is the legacy ladder and `decide_v2()` the new one. Both answer one question: given where the outage
stands, what should the Watchdog do this cycle? Neither does I/O or holds state, so every rule is unit-tested; the
monitoring loop executes the returned Decision. Which one drives recovery is `ACTION_MODE`: "shadow" (default)
runs the legacy ladder and only logs what v2 would have done, "live" runs v2.

Legacy rules (first matching branch wins), evaluated only once the cooldown since the last attempt has elapsed:

  internet confirmed down            -> nothing (no SSH or power action can succeed)
  SSH confirmed down (internet up)   -> power cycle at >= 5 failures, otherwise nothing
  API confirmed down (internet+SSH up)
        >= 15 failures -> power cycle      >= 10 -> reboot      >= 5 -> restart Docker
  (the former rebuild rung at 7 was removed: the cooldown meant it almost never ran, and rebuilding images is
   rarely the fix for an outage; the manual "Rebuild Docker" button remains)

v2 rules differ in three ways:
  * rungs: restart the API container (5), restart the whole stack (8), graceful reboot (11), power cycle (15),
    each with its own cooldown before the next rung;
  * HOLD: while a FRESH host report says the host is overloaded, recovery waits (at most `overload_hold_seconds`
    per outage): restarting or cutting power on a thrashing Pi usually makes things worse;
  * VETO: a FRESH host report with storage trouble (disk full, SMART, missing mount, big WAL) withholds the
    power cycle: cutting power cannot fix those and risks corrupting the database. The owner is alerted and can
    still power-cycle by hand from the status page.
  A stale, missing or unknown report never holds or vetoes: a hung host is exactly when the report goes stale.
"""
from dataclasses import dataclass, field

NONE = "none"
RESTART = "restart_docker"          # legacy: docker compose up -d
REBOOT = "reboot"
POWER_CYCLE = "power_cycle"
RESTART_API = "restart_api"         # v2: restart the API container (falls back to the stack)
RESTART_STACK = "restart_stack"     # v2: docker compose up -d via the gate


@dataclass(frozen=True)
class LadderConfig:
    cooldown_seconds: float
    internet_fail_threshold: int
    api_fail_threshold: int
    ssh_fail_threshold: int
    restart_at: int = 5
    reboot_at: int = 10
    power_cycle_at: int = 15
    ssh_power_cycle_at: int = 5
    # v2
    v2_restart_api_at: int = 5
    v2_restart_stack_at: int = 8
    v2_reboot_at: int = 11
    v2_power_cycle_at: int = 15
    cooldown_after: dict = field(default_factory=lambda: {RESTART_API: 120, RESTART_STACK: 180, REBOOT: 300,
                                                          POWER_CYCLE: 300})
    overload_hold_seconds: float = 1200


@dataclass(frozen=True)
class Decision:
    action: str = NONE
    log: str = ""           # what the loop logs (warning level) when this decision is taken
    pico: str = ""          # text for the Pico display
    notify: str = ""        # text for the push notification
    hold: bool = False      # v2: recovery is on hold because the host is overloaded
    veto: str = ""          # v2: the action that would have run was withheld, and why


@dataclass(frozen=True)
class HostView:
    """What the ladder may rely on from the host observer: only ever built from a FRESH report."""
    fresh: bool = False
    storage_trouble: bool = False
    overloaded: bool = False


def host_view(summary: dict | None, now: float, max_age_seconds: float = 600) -> HostView:
    if not summary or not summary.get("known"):
        return HostView()
    if now - float(summary.get("polled_at", 0)) > max_age_seconds:
        return HostView()
    if summary.get("report_state") in (None, "missing", "stale", "unreadable"):
        return HostView()
    return HostView(True, bool(summary.get("storage_trouble")), bool(summary.get("overloaded")))


def decide(consecutive_failures: int, now: float, last_recovery_at: float, internet_ok: bool, api_ok: bool,
           ssh_ok: bool, ssh_failures: int, cfg: LadderConfig) -> Decision:
    """The legacy ladder."""
    if not (now - last_recovery_at) > cfg.cooldown_seconds:
        return Decision()
    cf = consecutive_failures
    internet_confirmed_down = not internet_ok and cf >= cfg.internet_fail_threshold
    api_confirmed_down = not api_ok and cf >= cfg.api_fail_threshold
    ssh_confirmed_down = not ssh_ok and ssh_failures >= cfg.ssh_fail_threshold

    if internet_confirmed_down:
        return Decision(NONE, log="Internet confirmed down — skipping recovery actions.")
    if ssh_confirmed_down:
        if cf >= cfg.ssh_power_cycle_at:
            return Decision(POWER_CYCLE, log="SSH confirmed down — power cycling.",
                            pico="SSH unreachable — power cycling", notify="SSH confirmed down.")
        return Decision()
    if api_confirmed_down:
        if cf >= cfg.power_cycle_at:
            return Decision(POWER_CYCLE, log="API confirmed down — Shelly power cycle.",
                            pico="API still down — power cycling", notify="API still down.")
        if cf >= cfg.reboot_at:
            return Decision(REBOOT, log="API confirmed down — rebooting via SSH.",
                            pico="Rebuild failed — rebooting the Pi", notify="Attempting reboot via SSH.")
        if cf >= cfg.restart_at:
            return Decision(RESTART, log="API confirmed down — restarting Docker.",
                            pico="Self-healing — restarting containers", notify="Attempting Docker restart.")
    return Decision()


def decide_v2(consecutive_failures: int, now: float, last_recovery_at: float, last_action: str | None,
              internet_ok: bool, api_ok: bool, ssh_ok: bool, ssh_failures: int, host: HostView,
              hold_since: float | None, cfg: LadderConfig, rung_failures: int | None = None) -> Decision:
    """The new ladder: per-rung cooldowns, overload hold, storage-trouble veto on power cycles.

    `rung_failures` is the failure count used to pick the rung: the loop passes the failures minus the cycles spent
    on hold, so that after a hold the ladder starts from the first rung instead of jumping to a power cycle.
    The confirmed-down tests still use the real `consecutive_failures`."""
    cooldown = cfg.cooldown_after.get(last_action, cfg.cooldown_seconds)
    if not (now - last_recovery_at) > cooldown:
        return Decision()
    cf = consecutive_failures
    rung = cf if rung_failures is None else rung_failures
    internet_confirmed_down = not internet_ok and cf >= cfg.internet_fail_threshold
    api_confirmed_down = not api_ok and cf >= cfg.api_fail_threshold
    ssh_confirmed_down = not ssh_ok and ssh_failures >= cfg.ssh_fail_threshold

    want = Decision()
    if internet_confirmed_down:
        return Decision(NONE, log="Internet confirmed down — skipping recovery actions.")
    if ssh_confirmed_down:
        if rung >= cfg.ssh_power_cycle_at:
            want = Decision(POWER_CYCLE, log="SSH confirmed down — power cycling.",
                            pico="SSH unreachable — power cycling", notify="SSH confirmed down.")
    elif api_confirmed_down:
        if rung >= cfg.v2_power_cycle_at:
            want = Decision(POWER_CYCLE, log="API confirmed down — Shelly power cycle.",
                            pico="API still down — power cycling", notify="API still down.")
        elif rung >= cfg.v2_reboot_at:
            want = Decision(REBOOT, log="API confirmed down — graceful reboot via the gate.",
                            pico="Containers failed — rebooting the Pi", notify="Attempting graceful reboot.")
        elif rung >= cfg.v2_restart_stack_at:
            want = Decision(RESTART_STACK, log="API confirmed down — restarting the Docker stack.",
                            pico="Self-healing — restarting containers", notify="Attempting Docker stack restart.")
        elif rung >= cfg.v2_restart_api_at:
            want = Decision(RESTART_API, log="API confirmed down — restarting the API container.",
                            pico="Self-healing — restarting the API", notify="Attempting API container restart.")
    if want.action == NONE:
        return want

    if host.fresh and host.overloaded:
        if hold_since is None or (now - hold_since) < cfg.overload_hold_seconds:
            return Decision(NONE, hold=True, log=f"Recovery on hold: host is overloaded (would have run {want.action}).")
    if want.action == POWER_CYCLE and host.fresh and host.storage_trouble:
        return Decision(NONE, veto="storage_trouble",
                        log="Power cycle withheld: the host reports storage trouble (cutting power cannot fix it "
                            "and risks corruption). Manual decision needed.")
    return want
