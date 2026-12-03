"""The new ladder: rungs, per-rung cooldowns, overload hold, storage-trouble veto, host freshness."""
import pytest

import ladder
from ladder import Decision, HostView, LadderConfig, decide_v2, host_view

CFG = LadderConfig(cooldown_seconds=300, internet_fail_threshold=2, api_fail_threshold=2, ssh_fail_threshold=2)
NOW = 1_800_000_000.0
FRESH = HostView(True, False, False)


def v2(cf, last_age=10_000, last_action=None, internet=True, api=False, ssh=True, sshf=0, host=FRESH, hold=None):
    return decide_v2(cf, NOW, NOW - last_age, last_action, internet, api, ssh, sshf, host, hold, CFG)


@pytest.mark.parametrize("cf,action", [
    (4, ladder.NONE), (5, ladder.RESTART_API), (7, ladder.RESTART_API), (8, ladder.RESTART_STACK),
    (10, ladder.RESTART_STACK), (11, ladder.REBOOT), (14, ladder.REBOOT), (15, ladder.POWER_CYCLE),
    (40, ladder.POWER_CYCLE)])
def test_rungs(cf, action):
    assert v2(cf).action == action


def test_per_rung_cooldowns():
    # after an API-container restart the next rung may run after 120 s (not 300)
    assert v2(8, last_age=100, last_action=ladder.RESTART_API).action == ladder.NONE
    assert v2(8, last_age=121, last_action=ladder.RESTART_API).action == ladder.RESTART_STACK
    # after a stack restart: 180 s; after a reboot: 300 s
    assert v2(11, last_age=179, last_action=ladder.RESTART_STACK).action == ladder.NONE
    assert v2(11, last_age=181, last_action=ladder.RESTART_STACK).action == ladder.REBOOT
    assert v2(15, last_age=299, last_action=ladder.REBOOT).action == ladder.NONE
    assert v2(15, last_age=301, last_action=ladder.REBOOT).action == ladder.POWER_CYCLE
    # unknown / no previous action: the base cooldown
    assert v2(5, last_age=299, last_action=None).action == ladder.NONE
    assert v2(5, last_age=301, last_action=None).action == ladder.RESTART_API


def test_internet_down_and_ssh_down_branches():
    d = v2(20, internet=False)
    assert d.action == ladder.NONE and "Internet" in d.log
    assert v2(5, api=True, ssh=False, sshf=2).action == ladder.POWER_CYCLE
    assert v2(4, api=True, ssh=False, sshf=2).action == ladder.NONE
    assert v2(5, api=True, ssh=False, sshf=1).action == ladder.NONE


def test_overload_holds_every_rung_then_expires():
    over = HostView(True, False, True)
    for cf in (5, 8, 11, 15):
        d = v2(cf, host=over, hold=None)
        assert d.action == ladder.NONE and d.hold and not d.veto
    assert v2(5, host=over, hold=NOW - 1199).hold is True
    assert v2(5, host=over, hold=NOW - 1200).action == ladder.RESTART_API     # the hold cannot block forever
    assert v2(15, host=over, hold=NOW - 5000).action == ladder.POWER_CYCLE


def test_storage_trouble_withholds_only_the_power_cycle():
    bad = HostView(True, True, False)
    d = v2(15, host=bad)
    assert d.action == ladder.NONE and d.veto == "storage_trouble" and "withheld" in d.log
    for cf, action in [(5, ladder.RESTART_API), (8, ladder.RESTART_STACK), (11, ladder.REBOOT)]:
        assert v2(cf, host=bad).action == action        # a graceful reboot can still fix a missing mount
    assert v2(5, api=True, ssh=False, sshf=2, host=bad).veto == "storage_trouble"


def test_unknown_or_stale_host_never_holds_or_vetoes():
    for h in (HostView(), HostView(False, True, True)):
        assert v2(15, host=h).action == ladder.POWER_CYCLE
        assert v2(5, host=h).action == ladder.RESTART_API


def test_overload_wins_over_storage_veto_ordering_is_hold_first():
    both = HostView(True, True, True)
    assert v2(15, host=both, hold=None).hold is True
    assert v2(15, host=both, hold=NOW - 5000).veto == "storage_trouble"


def test_decision_texts_present():
    for cf in (5, 8, 11, 15):
        d = v2(cf)
        assert d.log and d.pico and d.notify


@pytest.mark.parametrize("summary,expected", [
    (None, HostView()),
    ({"known": False}, HostView()),
    ({"known": True, "polled_at": NOW, "report_state": "ok", "storage_trouble": True, "overloaded": False},
     HostView(True, True, False)),
    ({"known": True, "polled_at": NOW - 601, "report_state": "ok", "storage_trouble": True}, HostView()),
    ({"known": True, "polled_at": NOW, "report_state": "stale", "overloaded": True}, HostView()),
    ({"known": True, "polled_at": NOW, "report_state": "missing", "overloaded": True}, HostView()),
    ({"known": True, "polled_at": NOW, "report_state": None, "overloaded": True}, HostView()),
    ({"known": True, "polled_at": NOW, "report_state": "critical", "overloaded": True}, HostView(True, False, True)),
])
def test_host_view_freshness(summary, expected):
    assert host_view(summary, NOW) == expected


def test_rung_failures_discounts_held_cycles_but_confirmation_uses_real_count():
    # 25 real failures, 20 of them on hold: the ladder starts at the first rung, not at the power cycle.
    d = decide_v2(25, NOW, 0.0, None, True, False, True, 0, FRESH, None, CFG, rung_failures=5)
    assert d.action == ladder.RESTART_API
    # but API-down confirmation still needs the real count (2 failures minimum)
    assert decide_v2(1, NOW, 0.0, None, True, False, True, 0, FRESH, None, CFG, rung_failures=5).action == ladder.NONE
