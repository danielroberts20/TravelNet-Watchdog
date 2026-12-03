"""The escalation ladder: pure decision function, pinned against the original inline rules."""
import itertools

import pytest

import ladder
from ladder import LadderConfig, decide

CFG = LadderConfig(cooldown_seconds=300, internet_fail_threshold=2, api_fail_threshold=2, ssh_fail_threshold=2)
NOW = 1_800_000_000.0


def reference(cf, now, last_recovery_at, internet_ok, api_ok, ssh_ok, ssh_failures, cfg=CFG):
    """The rules exactly as they were written inline in watchdog.py before the refactor (names mapped to actions)."""
    cooldown_elapsed = (now - last_recovery_at) > cfg.cooldown_seconds
    if not cooldown_elapsed:
        return ("none", "", "")
    internet_confirmed_down = not internet_ok and cf >= cfg.internet_fail_threshold
    api_confirmed_down = not api_ok and cf >= cfg.api_fail_threshold
    ssh_confirmed_down = not ssh_ok and ssh_failures >= cfg.ssh_fail_threshold
    if internet_confirmed_down:
        return ("none", "", "")
    elif ssh_confirmed_down and not internet_confirmed_down:
        if cf >= 5:
            return ("power_cycle", "SSH unreachable — power cycling", "SSH confirmed down.")
    elif api_confirmed_down:
        if cf >= 15:
            return ("power_cycle", "API still down — power cycling", "API still down.")
        elif cf >= 10:
            return ("reboot", "Rebuild failed — rebooting the Pi", "Attempting reboot via SSH.")
        elif cf >= 7:
            return ("docker_rebuild", "Containers failed — rebuilding (few mins)", "Attempting Docker rebuild.")
        elif cf >= 5:
            return ("docker_restart", "Self-healing — restarting containers", "Attempting Docker restart.")
    return ("none", "", "")


NAMES = {ladder.NONE: "none", ladder.RESTART: "docker_restart", ladder.REBUILD: "docker_rebuild",
         ladder.REBOOT: "reboot", ladder.POWER_CYCLE: "power_cycle"}


def test_equivalent_to_original_rules_over_full_grid():
    checked = 0
    for cf, since, internet, api, ssh, sshf in itertools.product(
            range(0, 21), (0, 299, 300, 301, 10_000), (True, False), (True, False), (True, False), (0, 1, 2, 3)):
        got = decide(cf, NOW, NOW - since, internet, api, ssh, sshf, CFG)
        want = reference(cf, NOW, NOW - since, internet, api, ssh, sshf)
        assert (NAMES[got.action], got.pico, got.notify) == want, (cf, since, internet, api, ssh, sshf)
        checked += 1
    assert checked == 21 * 5 * 2 * 2 * 2 * 4


@pytest.mark.parametrize("cf,action", [(4, "none"), (5, "docker_restart"), (6, "docker_restart"), (7, "docker_rebuild"),
                                       (9, "docker_rebuild"), (10, "reboot"), (14, "reboot"), (15, "power_cycle"),
                                       (40, "power_cycle")])
def test_api_down_escalation(cf, action):
    d = decide(cf, NOW, 0.0, True, False, True, 0, CFG)
    assert NAMES[d.action] == action


def test_cooldown_blocks_everything():
    assert decide(20, NOW, NOW - 100, True, False, True, 0, CFG).action == ladder.NONE
    assert decide(20, NOW, NOW - 300, True, False, True, 0, CFG).action == ladder.NONE   # not strictly greater
    assert decide(20, NOW, NOW - 301, True, False, True, 0, CFG).action == ladder.POWER_CYCLE


def test_internet_down_blocks_actions_and_logs():
    d = decide(20, NOW, 0.0, False, False, True, 0, CFG)
    assert d.action == ladder.NONE and "Internet confirmed down" in d.log


def test_ssh_down_power_cycles_only_from_five_failures():
    assert decide(4, NOW, 0.0, True, True, False, 2, CFG).action == ladder.NONE
    assert decide(5, NOW, 0.0, True, True, False, 2, CFG).action == ladder.POWER_CYCLE
    assert decide(5, NOW, 0.0, True, True, False, 1, CFG).action == ladder.NONE     # SSH not yet confirmed


def test_ssh_branch_does_not_fall_through_to_api_branch():
    # SSH confirmed down at < 5 failures, API also down: the original did nothing (no Docker restart).
    assert decide(4, NOW, 0.0, True, False, False, 2, CFG).action == ladder.NONE


def test_decisions_carry_the_texts_the_loop_sends():
    d = decide(7, NOW, 0.0, True, False, True, 0, CFG)
    assert d.log == "API confirmed down — rebuilding Docker." and d.pico and d.notify
