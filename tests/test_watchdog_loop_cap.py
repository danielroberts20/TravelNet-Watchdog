"""The monitoring loop: automatic power cycles are capped per outage, and state survives a restart."""
import logging
import types
from unittest.mock import patch

import pytest

import recovery_state


@pytest.fixture(scope="module")
def wd():
    # Importing the module configures logging with a file handler on a path that only exists on the Pi.
    with patch("logging.handlers.RotatingFileHandler", lambda *a, **k: logging.NullHandler()):
        import watchdog
    return watchdog


class Stop(Exception):
    pass


def run_cycles(wd, state_path, cycles, start=1_800_000_000.0, healthy_after=None, api_down=True):
    """Run the real loop for `cycles` cycles (60 s apart) against failing checks; return the recorded calls."""
    calls = {"power": 0, "alerts": [], "docker": 0}
    clock = {"t": start, "cycle": 0}

    def sleep(_):
        clock["cycle"] += 1
        clock["t"] += 60
        if clock["cycle"] >= cycles:
            raise Stop

    fake_time = types.SimpleNamespace(time=lambda: clock["t"], sleep=sleep)

    def api():
        down = api_down and not (healthy_after is not None and clock["cycle"] >= healthy_after)
        return (not down), "stub"

    def ssh():
        up = not (api_down and not (healthy_after is not None and clock["cycle"] >= healthy_after))
        return up, up, "stub"

    def power():
        calls["power"] += 1
        return True, "stub"

    def notify(title, body, *a, **k):
        calls["alerts"].append((title, body))

    patches = {
        "time": fake_time, "STATE_PATH": str(state_path),
        # the loop must never write the real incident history
        "INCIDENT_LOG_PATH": str(state_path) + ".incidents", "INCIDENT_OPEN_PATH": str(state_path) + ".incident",
        "last_manual_action": lambda: {},
        "start_server": lambda: None, "check_internet": lambda: (True, "ok"),
        "check_lan_ping": lambda: (True, "ok"), "check_tailscale_ping": lambda: (True, "ok"),
        "check_api": api, "check_shelly": lambda: (True, "ok"), "check_cloudflare": lambda: (True, "ok"),
        "check_ssh": ssh, "check_prefect_server": lambda: (True, "ok"), "check_prefect_serve": lambda: (True, "ok"),
        "check_prefect_recent_flow": lambda: (True, "ok"), "check_cert_expiry": lambda: [],
        "mirror_travelnet_logs": lambda: None, "push_heartbeat": lambda *a, **k: None,
        "update_watchdog_state": lambda **k: None, "notify": notify,
        "_push_to_pico": lambda *a, **k: None, "_push_maintenance_to_pico": lambda *a, **k: None,
        "is_maintenance_mode": lambda: False, "is_maintenance_forced": lambda: False,
        "clear_maintenance_mode": lambda: None, "shelly_power_cycle": power,
        "gate_restart_api": lambda: (True, "stub"), "gate_restart_stack": lambda: (True, "stub"),
        "gate_reboot": lambda: (True, "stub"), "ACTION_MODE": "shadow",
        "ssh_restart_docker": lambda: (True, "stub"),
        "ssh_reboot_travelnet": lambda: (True, "stub"),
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
    return calls


def test_power_cycles_stop_at_the_cap_and_the_owner_is_told(wd, tmp_path):
    calls = run_cycles(wd, tmp_path / "state.json", cycles=60)
    assert calls["power"] == 2                                          # MAX_AUTO_POWER_CYCLES, not one every 5 min
    finals = [a for a in calls["alerts"] if "manual intervention" in a[1]]
    assert len(finals) == 1                                              # alerted once, not every cycle


def test_a_restart_in_the_middle_of_an_outage_does_not_get_extra_power_cycles(wd, tmp_path):
    state = tmp_path / "state.json"
    first = run_cycles(wd, state, cycles=14)                             # outage: cycles happen
    assert first["power"] >= 1
    # The Watchdog Pi reboots (fresh process, same state file): the allowance already used is remembered.
    second = run_cycles(wd, state, cycles=60, start=1_800_000_000.0 + 14 * 60 + 120)
    assert first["power"] + second["power"] == 2


def test_recovery_re_arms_the_allowance(wd, tmp_path):
    state = tmp_path / "state.json"
    run_cycles(wd, state, cycles=60)                                     # cap reached
    assert recovery_state.load_state(str(state))["power_cycles"] == 2
    run_cycles(wd, state, cycles=6, start=1_800_000_000.0 + 3600 * 2, healthy_after=0, api_down=False)
    saved = recovery_state.load_state(str(state))
    assert saved["power_cycles"] == 0 and saved["notified_final"] is False


def test_state_file_is_written_during_an_outage(wd, tmp_path):
    state = tmp_path / "state.json"
    run_cycles(wd, state, cycles=8)
    saved = recovery_state.load_state(str(state))
    assert saved["consecutive_failures"] >= 5 and "saved_at" in saved


def _started(calls):
    return [a for a in calls["alerts"] if a[1] == "Watchdog started."]


def test_started_push_is_sent_once_then_quiet_on_quick_restarts(wd, tmp_path):
    state = tmp_path / "state.json"
    first = run_cycles(wd, state, cycles=3, api_down=False)
    assert len(_started(first)) == 1
    again = run_cycles(wd, state, cycles=3, api_down=False, start=1_800_000_000.0 + 600)     # reboot 10 min later
    assert _started(again) == []


def test_started_push_returns_after_the_quiet_window(wd, tmp_path):
    state = tmp_path / "state.json"
    run_cycles(wd, state, cycles=3, api_down=False)
    later = run_cycles(wd, state, cycles=3, api_down=False, start=1_800_000_000.0 + 7 * 3600)
    assert len(_started(later)) == 1
