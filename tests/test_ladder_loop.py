"""The loop executes ladder decisions exactly as the original inline code did (call order, cycle, cooldown)."""
import logging
import types
from unittest.mock import patch

import pytest


@pytest.fixture(scope="module")
def wd():
    with patch("logging.handlers.RotatingFileHandler", lambda *a, **k: logging.NullHandler()):
        import watchdog
    return watchdog


class Stop(Exception):
    pass


def sequence(wd, state_path, cycles, ssh_down=False):
    """(cycle, action) for every recovery call the real loop makes while the API (and optionally SSH) is down."""
    seen = []
    clock = {"t": 1_800_000_000.0, "cycle": 0}

    def sleep(_):
        clock["cycle"] += 1
        clock["t"] += 60
        if clock["cycle"] >= cycles:
            raise Stop

    def rec(name):
        def f():
            seen.append((clock["cycle"], name))
            return True, "stub"
        return f

    patches = {
        "time": types.SimpleNamespace(time=lambda: clock["t"], sleep=sleep), "STATE_PATH": str(state_path),
        # the loop must never write the real incident history
        "INCIDENT_LOG_PATH": str(state_path) + ".incidents", "INCIDENT_OPEN_PATH": str(state_path) + ".incident",
        "OUTAGE_LOG_PATH": str(state_path) + ".outages", "OUTAGE_OPEN_PATH": str(state_path) + ".outage",
        "CONNLOG_PATH": str(state_path) + ".connlog", "check_router_and_public": lambda: (True, True),
        "last_manual_action": lambda: {},
        "start_server": lambda: None, "check_internet": lambda: (True, "ok"),
        "check_lan_ping": lambda: (True, "ok"), "check_tailscale_ping": lambda: (True, "ok"),
        "check_api": lambda: (False, "stub"), "check_shelly": lambda: (True, "ok"),
        "check_cloudflare": lambda: (True, "ok"),
        "check_ssh": lambda: ((not ssh_down),) * 2 + ("stub",),
        "check_prefect_server": lambda: (True, "ok"), "check_prefect_serve": lambda: (True, "ok"),
        "check_prefect_recent_flow": lambda: (True, "ok"), "check_cert_expiry": lambda: [],
        "mirror_travelnet_logs": lambda: None, "push_heartbeat": lambda *a, **k: None,
        "update_watchdog_state": lambda **k: None, "notify": lambda *a, **k: None,
        "_push_to_pico": lambda *a, **k: None, "_push_maintenance_to_pico": lambda *a, **k: None,
        "is_maintenance_mode": lambda: False, "is_maintenance_forced": lambda: False,
        "clear_maintenance_mode": lambda: None, "shelly_power_cycle": rec("power_cycle"),
        "gate_restart_api": lambda: (True, "stub"), "gate_restart_stack": lambda: (True, "stub"),
        "gate_reboot": lambda: (True, "stub"), "ACTION_MODE": "shadow",
        "ssh_restart_docker": rec("restart"), "ssh_reboot_travelnet": rec("reboot"),
    }
    ctxs = [patch.object(wd, k, v) for k, v in patches.items()]
    for c in ctxs:
        c.start()
    try:
        with pytest.raises(Stop):
            wd.run()
    finally:
        for c in ctxs:
            c.stop()
    return seen


def test_api_outage_call_sequence(wd, tmp_path):
    assert sequence(wd, tmp_path / "s.json", cycles=40) == EXPECTED_API_DOWN


def test_ssh_outage_call_sequence(wd, tmp_path):
    assert sequence(wd, tmp_path / "s.json", cycles=25, ssh_down=True) == EXPECTED_SSH_DOWN


# Recorded from the ORIGINAL inline loop (before ladder.py existed). Note the rebuild rung never fires: the
# 5-minute cooldown after the restart at 5 failures has not elapsed at 7, and by 10 the reboot rung applies.
EXPECTED_API_DOWN = [(4, "restart"), (10, "reboot"), (16, "power_cycle"), (22, "power_cycle")]
EXPECTED_SSH_DOWN = [(4, "power_cycle"), (10, "power_cycle")]
