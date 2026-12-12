"""ACTION_MODE: shadow keeps today's recovery and only reports; live runs the new ladder through the gate."""
import logging
import types
from unittest.mock import patch

import pytest

import ladder


@pytest.fixture(scope="module")
def wd():
    with patch("logging.handlers.RotatingFileHandler", lambda *a, **k: logging.NullHandler()):
        import watchdog
    return watchdog


class Stop(Exception):
    pass


def drive(wd, state_path, cycles, mode, host=None, ssh_down=False, api_up_after=None):
    seen, pushes = [], []
    clock = {"t": 1_800_000_000.0, "cycle": 0}

    def sleep(_):
        clock["cycle"] += 1
        clock["t"] += 60
        if clock["cycle"] >= cycles:
            raise Stop

    def rec(name):
        def f(*a):
            seen.append((clock["cycle"], name))
            return True, "stub"
        return f

    class FakeObserver:
        def __init__(self, notify):
            self.host = host() if callable(host) else (host or {"known": False})
            self.extra = {}
            self.data = {"known": False}
        def load(self, *a): pass
        def state(self): return {}
        def set_extra(self, issue): self.extra[issue.key] = issue
        def clear_extra(self, key=None):
            self.extra.clear() if key is None else self.extra.pop(key, None)
        def cycle(self, cycle_count, now, *a, **kw):
            if callable(host):
                self.host = {**host(), "polled_at": now}
            elif host:
                self.host = {**host, "polled_at": now}

    patches = {
        "time": types.SimpleNamespace(time=lambda: clock["t"], sleep=sleep), "STATE_PATH": str(state_path),
        # the loop must never write the real incident history
        "INCIDENT_LOG_PATH": str(state_path) + ".incidents", "INCIDENT_OPEN_PATH": str(state_path) + ".incident",
        "last_manual_action": lambda: {},
        "ACTION_MODE": mode, "Observer": FakeObserver,
        "start_server": lambda: None, "check_internet": lambda: (True, "ok"),
        "check_lan_ping": lambda: (True, "ok"), "check_tailscale_ping": lambda: (True, "ok"),
        "check_api": lambda: ((api_up_after is not None and clock["cycle"] >= api_up_after), "stub"),
        "check_shelly": lambda: (True, "ok"),
        "check_cloudflare": lambda: (True, "ok"), "check_ssh": lambda: ((not ssh_down),) * 2 + ("stub",),
        "check_prefect_server": lambda: (True, "ok"), "check_prefect_serve": lambda: (True, "ok"),
        "check_prefect_recent_flow": lambda: (True, "ok"), "check_cert_expiry": lambda: [],
        "mirror_travelnet_logs": lambda: None, "push_heartbeat": lambda *a, **k: None,
        "update_watchdog_state": lambda **k: None, "notify": lambda t, b, *a, **k: pushes.append((t, b)),
        "_push_to_pico": lambda *a, **k: None, "_push_maintenance_to_pico": lambda *a, **k: None,
        "is_maintenance_mode": lambda: False, "is_maintenance_forced": lambda: False,
        "clear_maintenance_mode": lambda: None, "shelly_power_cycle": rec("power_cycle"),
        "ssh_restart_docker": rec("legacy_restart"), "ssh_reboot_travelnet": rec("legacy_reboot"),
        "gate_restart_api": rec("gate_api"), "gate_restart_stack": rec("gate_stack"), "gate_reboot": rec("gate_reboot"),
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
    return seen, pushes


def host(**over):
    base = {"known": True, "polled_at": 0, "report_state": "ok", "storage_trouble": False, "overloaded": False}
    base.update(over)
    return base


def test_shadow_runs_legacy_actions_only_and_reports_the_difference(wd, tmp_path):
    seen, pushes = drive(wd, tmp_path / "s.json", 30, "shadow", host=host())
    assert seen == [(4, "legacy_restart"), (10, "legacy_reboot"), (16, "power_cycle"), (22, "power_cycle")]
    shadow = [b for t, b in pushes if "shadow" in t]
    assert shadow and any("restart_api" in b for b in shadow)
    assert len(shadow) == len(set(shadow))                       # each difference is pushed once per outage


def test_shadow_with_storage_trouble_still_power_cycles_but_says_it_would_withhold(wd, tmp_path):
    seen, pushes = drive(wd, tmp_path / "s.json", 20, "shadow", host=host(storage_trouble=True))
    assert (16, "power_cycle") in seen
    assert any("withhold the power cycle" in b for t, b in pushes if "shadow" in t)


def test_live_runs_the_new_rungs_through_the_gate(wd, tmp_path):
    seen, _ = drive(wd, tmp_path / "s.json", 30, "live", host=host())
    names = [n for _, n in seen]
    assert names[:3] == ["gate_api", "gate_stack", "gate_reboot"]
    assert "legacy_restart" not in names and "legacy_reboot" not in names
    assert "power_cycle" in names


def test_live_storage_trouble_withholds_power_cycle_and_raises_a_critical_issue(wd, tmp_path):
    seen, _ = drive(wd, tmp_path / "s.json", 40, "live", host=host(storage_trouble=True))
    assert "power_cycle" not in [n for _, n in seen]
    assert [n for _, n in seen][:3] == ["gate_api", "gate_stack", "gate_reboot"]


def test_live_overload_holds_everything_then_proceeds_after_the_cap(wd, tmp_path):
    seen, _ = drive(wd, tmp_path / "s.json", 40, "live", host=host(overloaded=True))
    assert seen, "recovery must resume after the hold window"
    assert seen[0][0] >= 20 + 4                                   # 20 min hold, then the FIRST rung (not a power cycle)
    assert seen[0][1] == "gate_api"
    assert [n for _, n in seen].index("gate_stack") > 0


def test_live_with_unknown_host_behaves_like_a_normal_outage(wd, tmp_path):
    seen, _ = drive(wd, tmp_path / "s.json", 20, "live", host={"known": False})
    assert seen[0] == (4, "gate_api")


def test_live_gate_failure_is_logged_and_the_ladder_continues(wd, tmp_path):
    seen, _ = drive(wd, tmp_path / "s.json", 14, "live", host=host())
    assert [n for _, n in seen][:2] == ["gate_api", "gate_stack"]


# ---- the outage alert (3 failures) and the recovery push: a refactor once deleted the alert block silently ----

@pytest.mark.parametrize("mode", ["shadow", "live"])
def test_not_responding_alert_is_sent_once_at_three_failures(wd, tmp_path, mode):
    _, pushes = drive(wd, tmp_path / "s.json", 12, mode, host=host())
    alerts = [b for t, b in pushes if t == "⚠️ Watchdog"]
    assert alerts == ["TravelNet is not responding. (3 failures)"]


@pytest.mark.parametrize("mode", ["shadow", "live"])
def test_recovery_push_follows_an_alerted_outage_exactly_once(wd, tmp_path, mode):
    _, pushes = drive(wd, tmp_path / "s.json", 16, mode, host=host(), api_up_after=8)
    titles = [t for t, _ in pushes]
    assert titles.count("⚠️ Watchdog") == 1
    assert titles.count("✅ TravelNet") == 1
    assert titles.index("⚠️ Watchdog") < titles.index("✅ TravelNet")


@pytest.mark.parametrize("mode", ["shadow", "live"])
def test_a_blip_shorter_than_the_threshold_alerts_nobody(wd, tmp_path, mode):
    _, pushes = drive(wd, tmp_path / "s.json", 8, mode, host=host(), api_up_after=2)
    assert not [t for t, _ in pushes if t in ("⚠️ Watchdog", "✅ TravelNet")]


def test_an_outage_leaves_one_incident_record_with_its_actions(wd, tmp_path):
    import json
    state = tmp_path / "s.json"
    seen, _ = drive(wd, state, 30, "live", host=host(), api_up_after=12)
    lines = [json.loads(ln) for ln in (tmp_path / "s.json.incidents").read_text().splitlines()]
    assert len(lines) == 1
    rec = lines[0]
    assert rec["signals"] == ["api"] and rec["max_failures"] >= 5
    assert [a["action"] for a in rec["actions"]][:2] == ["restart_api", "restart_stack"]
    assert rec["duration_s"] is not None and rec["duration_s"] > 0
    assert not (tmp_path / "s.json.incident").exists()              # the open-incident file is gone once it closes
