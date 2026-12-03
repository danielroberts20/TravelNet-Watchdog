"""Gate transport: only the fixed verbs, with the dedicated key, and the API restart falls back to the stack."""
import subprocess
from types import SimpleNamespace
from unittest.mock import patch

import actions


def run_stub(results):
    calls = []

    def fake(cmd, **kw):
        calls.append(cmd)
        r = results.pop(0)
        if isinstance(r, Exception):
            raise r
        return SimpleNamespace(returncode=r[0], stdout=r[1], stderr=r[2])
    return fake, calls


def test_gate_commands_use_the_gate_key_and_fixed_verbs():
    fake, calls = run_stub([(0, "ok", ""), (0, "ok", "")])
    with patch.object(actions.subprocess, "run", fake):
        assert actions.gate_restart_stack()[0] and actions.gate_reboot()[0]
    assert [c[-1] for c in calls] == ["restart-stack", "reboot-graceful"]
    for c in calls:
        assert c[c.index("-i") + 1] == actions.GATE_SSH_KEY and "BatchMode=yes" in c


def test_restart_api_uses_the_container_verb():
    fake, calls = run_stub([(0, "travelnet", "")])
    with patch.object(actions.subprocess, "run", fake):
        ok, detail = actions.gate_restart_api()
    assert ok and calls[0][-1] == "restart-container travelnet" and len(calls) == 1


def test_restart_api_falls_back_to_the_stack_when_the_container_restart_fails():
    fake, calls = run_stub([(1, "", "No such container"), (0, "up", "")])
    with patch.object(actions.subprocess, "run", fake):
        ok, detail = actions.gate_restart_api()
    assert ok and [c[-1] for c in calls] == ["restart-container travelnet", "restart-stack"]
    assert "No such container" in detail


def test_gate_failures_return_false_not_raise():
    fake, _ = run_stub([subprocess.TimeoutExpired("ssh", 1), OSError("boom"), (255, "", "refused")])
    with patch.object(actions.subprocess, "run", fake):
        assert actions.gate_restart_stack() == (False, "SSH command timed out")
        assert actions.gate_reboot()[0] is False
        ok, detail = actions.gate_restart_stack()
    assert ok is False and "refused" in detail
