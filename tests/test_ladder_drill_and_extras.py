"""The drill prints the expected story; observer extras and manual-action pushes work."""
import json
from unittest.mock import patch

import alerting
import ladder_drill
from alerting import Issue
from observer import Observer

NOW = 1_800_000_000.0


def test_drill_scenarios_tell_the_expected_story():
    plain = "\n".join(ladder_drill.replay(ladder_drill.SCENARIOS["hung-api (host fine)"]))
    assert "restart_api" in plain and "restart_stack" in plain and "reboot" in plain and "power_cycle" in plain
    storage = "\n".join(ladder_drill.replay(ladder_drill.SCENARIOS["storage trouble"]))
    assert "WITHHELD" in storage and "power_cycle" not in storage and "reboot" in storage
    over = ladder_drill.replay(ladder_drill.SCENARIOS["overloaded host"])
    assert "HOLD" in over[0] and any("restart_api" in l for l in over)
    assert int(over[1].split(":")[0].split()[-1]) >= 25                       # first rung only after the 20 min hold
    stale = "\n".join(ladder_drill.replay(ladder_drill.SCENARIOS["no host report (stale/hung)"]))
    assert "power_cycle" in stale and "HOLD" not in stale and "WITHHELD" not in stale


def test_drill_cli_filters_by_name(capsys):
    assert ladder_drill.main(["storage"]) == 0
    out = capsys.readouterr().out
    assert "storage trouble" in out and "overloaded host" not in out


def make_observer():
    sent = []
    obs = Observer(lambda t, b: sent.append((t, b)), fetch_api=lambda: None, fetch_gate=lambda now: None,
                   read_throttled=lambda: 0, read_disk=lambda: (10**10, 10**11),
                   email_fail_fn=lambda b: sent.append(("EMAIL", b)), email_clear_fn=lambda: sent.append(("EMAIL", "clear")),
                   poll_cycles=1000, confirm_polls=2, self_cycles=1)
    return obs, sent


def test_extra_issue_alerts_emails_when_critical_and_resolves():
    obs, sent = make_observer()
    obs.set_extra(Issue("power_cycle_withheld", "critical", "Power cycle withheld", "storage trouble"))
    obs.cycle(1, NOW, True, False, False, False)
    assert any("Power cycle withheld" in b for t, b in sent if t != "EMAIL")
    assert ("EMAIL", "Power cycle withheld: storage trouble") in sent
    obs.clear_extra()
    obs.cycle(2, NOW + 60, True, True, True, False)
    assert any("Resolved: Power cycle withheld" in b for _, b in sent) and ("EMAIL", "clear") in sent


def test_extra_issue_survives_while_in_maintenance_without_alerting():
    obs, sent = make_observer()
    obs.set_extra(Issue("recovery_hold", "warn", "Recovery on hold", "x"))
    obs.cycle(1, NOW, True, False, False, True)          # maintenance: nothing evaluated
    assert sent == []


def test_manual_actions_are_logged_and_pushed():
    import server
    pushed = []
    with patch.object(server, "_notify", lambda t, b: pushed.append((t, b))):
        server._run_action("power-cycle", lambda: (True, "done"))
        server._run_action("restart-docker", lambda: (False, "ssh failed"))
    assert pushed[0] == ("🛠️ Watchdog", "Manual action started: power-cycle")
    assert "succeeded" in pushed[1][1] and "FAILED" in pushed[3][1] and "ssh failed" in pushed[3][1]
