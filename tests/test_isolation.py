"""The isolation in conftest.py really bites: a test can never reach a real device, service or live setting."""
import os
import socket
import subprocess

import pytest

import actions
import config


def test_environment_is_pinned_to_safe_values():
    assert config.ACTION_MODE == "shadow" and config.SSH_TRANSPORT == "legacy"
    assert config.GATE_SSH_KEY.startswith("/nonexistent")
    assert ".invalid" in config.TRAVELNET_API_URL and config.TRAVELNET_LAN_HOST.startswith("192.0.2.")
    assert config.PUSHCUT_WEBHOOK_URL == "" and config.WATCHDOG_HEALTHCHECK_IO_PING_URL == ""
    for path in (config.STATE_PATH, config.MAINTENANCE_PATH, config.INCIDENT_LOG_PATH):
        assert path.startswith(os.path.realpath(os.environ["WATCHDOG_STATE_PATH"]).rsplit("/", 1)[0])


@pytest.mark.parametrize("argv", [["ssh", "host", "reboot"], ["/usr/bin/sudo", "reboot"], ["systemctl", "restart", "x"],
                                  ["docker", "restart", "travelnet"], ["curl", "http://example.com"]])
def test_real_dangerous_processes_are_refused(argv):
    with pytest.raises(AssertionError, match="real"):
        subprocess.run(argv, capture_output=True, timeout=5)


def test_non_local_network_connections_are_refused():
    s = socket.socket()
    try:
        with pytest.raises(AssertionError, match="real network"):
            s.connect(("8.8.8.8", 53))
        with pytest.raises(AssertionError, match="real network"):
            s.connect_ex(("192.0.2.10", 22))
    finally:
        s.close()


def test_the_real_gate_actions_cannot_run_under_test():
    """The 2026-12-12 incident: an unstubbed gate reboot reached the production Pi. It must now fail or be refused."""
    for fn in (actions.gate_reboot, actions.gate_restart_stack, actions.gate_restart_api, actions.gate_rebuild):
        try:
            ok, _ = fn()
        except AssertionError:
            continue
        assert ok is False
