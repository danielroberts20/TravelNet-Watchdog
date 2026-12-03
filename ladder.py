"""
The escalation ladder as a pure function.

`decide()` answers one question: given where the outage stands, what should the Watchdog do this cycle? It does
no I/O and holds no state, so every rule is unit-tested. The monitoring loop executes the returned Decision.

Rules (first matching branch wins), evaluated only once the cooldown since the last recovery attempt has elapsed:

  internet confirmed down            -> nothing (no SSH or power action can succeed)
  SSH confirmed down (internet up)   -> power cycle at >= 5 failures, otherwise nothing
  API confirmed down (internet+SSH up)
        >= 15 failures -> power cycle      >= 10 -> reboot      >= 7 -> rebuild      >= 5 -> restart Docker

This module reproduces the loop's original inline rules exactly; tests/test_ladder.py pins that equivalence.
"""
from dataclasses import dataclass

NONE = "none"
RESTART = "restart_docker"
REBUILD = "rebuild_docker"
REBOOT = "reboot"
POWER_CYCLE = "power_cycle"


@dataclass(frozen=True)
class LadderConfig:
    cooldown_seconds: float
    internet_fail_threshold: int
    api_fail_threshold: int
    ssh_fail_threshold: int
    restart_at: int = 5
    rebuild_at: int = 7
    reboot_at: int = 10
    power_cycle_at: int = 15
    ssh_power_cycle_at: int = 5


@dataclass(frozen=True)
class Decision:
    action: str = NONE
    log: str = ""           # what the loop logs (warning level) when this decision is taken
    pico: str = ""          # text for the Pico display
    notify: str = ""        # text for the push notification


def decide(consecutive_failures: int, now: float, last_recovery_at: float, internet_ok: bool, api_ok: bool,
           ssh_ok: bool, ssh_failures: int, cfg: LadderConfig) -> Decision:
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
        if cf >= cfg.rebuild_at:
            return Decision(REBUILD, log="API confirmed down — rebuilding Docker.",
                            pico="Containers failed — rebuilding (few mins)", notify="Attempting Docker rebuild.")
        if cf >= cfg.restart_at:
            return Decision(RESTART, log="API confirmed down — restarting Docker.",
                            pico="Self-healing — restarting containers", notify="Attempting Docker restart.")
    return Decision()
