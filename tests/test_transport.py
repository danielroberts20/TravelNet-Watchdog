"""SSH_TRANSPORT: 'legacy' keeps the original key/commands; 'gate' uses only the restricted key and its fixed verbs."""
import logging
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import actions
import checks
import config
import log_mirror
import transport


@pytest.fixture
def gate(monkeypatch):
    monkeypatch.setattr(config, "SSH_TRANSPORT", "gate")


@pytest.fixture
def legacy(monkeypatch):
    monkeypatch.setattr(config, "SSH_TRANSPORT", "legacy")


def ok(stdout=b"ok\n", rc=0, text=False):
    return SimpleNamespace(returncode=rc, stdout=stdout.decode() if text else stdout, stderr="" if text else b"")


def recorder(result):
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        return result
    return run, calls


def test_transport_selection(gate):
    assert transport.using_gate() and transport.ssh_key() == config.GATE_SSH_KEY


def test_transport_default_is_legacy(legacy):
    assert not transport.using_gate() and transport.ssh_key() == transport.LEGACY_KEY


def test_config_value_parsing(monkeypatch):
    import importlib
    import dotenv
    # config re-reads `.env` on reload; the real one (live mode, gate) must never leak into a test
    monkeypatch.setattr(dotenv, "load_dotenv", lambda *a, **k: False)
    for raw, want in [("gate", "gate"), (" GATE ", "gate"), ("legacy", "legacy"), ("anything", "legacy")]:
        monkeypatch.setenv("SSH_TRANSPORT", raw)
        assert importlib.reload(config).SSH_TRANSPORT == want
    monkeypatch.delenv("SSH_TRANSPORT")
    assert importlib.reload(config).SSH_TRANSPORT == "legacy"


# ---- check_ssh ----

def test_check_ssh_gate_uses_ping_verb_and_gate_key(gate):
    run, calls = recorder(ok())
    with patch.object(checks.subprocess, "run", run):
        ts, lan, _ = checks.check_ssh()
    assert ts and lan and len(calls) == 2
    for c in calls:
        assert c[c.index("-i") + 1] == config.GATE_SSH_KEY and c[-1] == "ping"


def test_check_ssh_legacy_unchanged(legacy):
    run, calls = recorder(ok())
    with patch.object(checks.subprocess, "run", run):
        checks.check_ssh()
    assert all(c[c.index("-i") + 1] == transport.LEGACY_KEY and c[-1] == "echo ok" for c in calls)


# ---- check_prefect_serve ----

def test_prefect_serve_gate_uses_verb(gate):
    run, calls = recorder(ok(b"ok\n"))
    with patch.object(checks.subprocess, "run", run):
        assert checks.check_prefect_serve() == (True, "ok")
    assert calls[0][-1] == "check-prefect-serve" and calls[0][calls[0].index("-i") + 1] == config.GATE_SSH_KEY


def test_prefect_serve_gate_reports_dead(gate):
    run, _ = recorder(ok(b"dead\n"))
    with patch.object(checks.subprocess, "run", run):
        assert checks.check_prefect_serve() == (False, "dead")


def test_prefect_serve_legacy_runs_docker_exec(legacy):
    run, calls = recorder(ok(b"ok\n"))
    with patch.object(checks.subprocess, "run", run):
        checks.check_prefect_serve()
    assert calls[0][-1].startswith("docker exec ") and "deployments" in calls[0][-1]


# ---- log mirror ----

def mirror(calls_result):
    run, calls = recorder(calls_result)
    fake = MagicMock()
    with patch.object(log_mirror.subprocess, "run", run), patch.object(log_mirror, "MIRROR_CONTAINERS", ["travelnet"]), \
         patch.dict(log_mirror._loggers, {"travelnet": fake}):
        log_mirror.mirror_travelnet_logs()
    return calls


def test_log_mirror_gate_uses_logs_verb(gate):
    calls = mirror(SimpleNamespace(returncode=0, stdout="line", stderr=""))
    assert calls[0][-1] == "logs travelnet" and calls[0][calls[0].index("-i") + 1] == config.GATE_SSH_KEY


def test_log_mirror_legacy_unchanged(legacy):
    calls = mirror(SimpleNamespace(returncode=0, stdout="line", stderr=""))
    assert calls[0][-1].startswith("docker logs --since 6m travelnet")


# ---- actions ----

def test_actions_delegate_to_gate_verbs(gate):
    run, calls = recorder(SimpleNamespace(returncode=0, stdout="x", stderr=""))
    with patch.object(actions.subprocess, "run", run):
        assert actions.ssh_restart_docker()[0] and actions.ssh_rebuild_docker()[0] and actions.ssh_reboot_travelnet()[0]
    assert [c[-1] for c in calls] == ["restart-stack", "rebuild-stack", "reboot-graceful"]
    assert all(c[c.index("-i") + 1] == config.GATE_SSH_KEY for c in calls)


def test_actions_legacy_still_use_the_old_key(legacy):
    run, calls = recorder(SimpleNamespace(returncode=0, stdout=b"x", stderr=b""))
    with patch.object(actions.subprocess, "run", run):
        actions.ssh_restart_docker()
    assert calls[0][calls[0].index("-i") + 1] == transport.LEGACY_KEY


def test_gate_mode_never_touches_the_old_key_for_the_main_pi(gate):
    run, calls = recorder(SimpleNamespace(returncode=0, stdout=b"ok\n", stderr=b""))
    with patch.object(checks.subprocess, "run", run), patch.object(actions.subprocess, "run", run):
        checks.check_ssh()
        checks.check_prefect_serve()
        actions.ssh_restart_docker(); actions.ssh_rebuild_docker(); actions.ssh_reboot_travelnet()
        actions.gate_restart_api()
    assert calls and not any(transport.LEGACY_KEY in c for c in calls)
