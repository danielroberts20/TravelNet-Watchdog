"""Per-container recovery: the rules, the shadow default, and how the real loop carries them."""
import logging
import types
from unittest.mock import patch

import pytest

import container_recovery as cr_mod
from container_recovery import ContainerRecovery, RESTART

T = 1_800_000_000.0
NAMES = ["server-prefect-worker-1", "trevor", "constellation"]
ALL = ["server-prefect-worker-1", "trevor", "constellation", "travelnet"]


def view(t, running):
    return {"known": True, "probed_at": t, "polled_at": t, "running": list(running) if running is not None else None}


def make(**kw):
    return ContainerRecovery(NAMES, grace_s=900, cooldown_s=1200, budget_n=2, window_s=6 * 3600, **kw)


def ev(c, t, running, **kw):
    kw = {"healthy": True, "maintenance": False, **kw}
    return {v.container: v for v in c.evaluate(t, view(t, running), **kw)}


def down(running_without="trevor"):
    return [n for n in ALL if n != running_without]


# ---------------- the rules ----------------

def test_a_running_container_is_left_alone():
    c = make()
    assert all(v.action != RESTART for v in c.evaluate(T, view(T, ALL), True, False))


def test_it_waits_for_docker_and_the_host_monitor_before_acting():
    c = make()
    assert ev(c, T, down())["trevor"].action != RESTART
    v = ev(c, T + 600, down())["trevor"]
    assert v.action != RESTART and "waiting" in v.why
    v = ev(c, T + 900, down())["trevor"]
    assert v.action == RESTART and v.down_for == 900 and v.since == T


def test_other_containers_are_not_touched_when_one_is_down():
    c = make()
    ev(c, T, down())
    out = ev(c, T + 1000, down())
    assert out["trevor"].action == RESTART
    assert out["server-prefect-worker-1"].action != RESTART and out["constellation"].action != RESTART


def test_a_container_that_comes_back_resets_its_clock():
    c = make()
    ev(c, T, down())
    ev(c, T + 600, ALL)
    assert ev(c, T + 1200, down())["trevor"].action != RESTART          # a new episode starts from zero
    assert ev(c, T + 2100, down())["trevor"].action == RESTART


@pytest.mark.parametrize("kw,fragment", [
    ({"healthy": False}, "ladder owns"), ({"maintenance": True}, "maintenance"),
    ({"overloaded": True}, "overloaded"), ({"storage_trouble": True}, "storage"),
])
def test_holds_and_vetoes_withhold_the_restart_and_say_why(kw, fragment):
    c = make()
    ev(c, T, down())
    v = ev(c, T + 1000, down(), **kw)["trevor"]
    assert v.action != RESTART and fragment in v.why and not v.exhausted
    assert ev(c, T + 1060, down())["trevor"].action == RESTART          # the moment the hold lifts it acts


def test_unknown_probe_does_nothing_and_remembers_the_episode():
    c = make()
    ev(c, T, down())
    for bad in (None, {"known": False}, view(T + 1000, None)):
        assert all(v.action != RESTART for v in c.evaluate(T + 1000, bad, True, False))
    stale = view(T + 1000, down())
    stale["polled_at"] = T - 5000                                      # our last poll is long ago
    assert all(v.action != RESTART for v in c.evaluate(T + 1000, stale, True, False))
    assert ev(c, T + 1000, down())["trevor"].action == RESTART          # the episode clock survived the gaps


def test_budget_and_cooldown_stop_a_restart_loop():
    c = make()
    ev(c, T, down())
    assert ev(c, T + 1000, down())["trevor"].action == RESTART
    c.record("trevor", T + 1000)
    v = ev(c, T + 1100, down())["trevor"]
    assert v.action != RESTART and "cooling" in v.why
    assert ev(c, T + 2300, down())["trevor"].action == RESTART
    c.record("trevor", T + 2300)
    v = ev(c, T + 3600, down())["trevor"]
    assert v.exhausted and v.action != RESTART
    assert ev(c, T + 2300 + 6 * 3600 + 1, down())["trevor"].action == RESTART


def test_the_budget_is_kept_across_a_restart_of_the_watchdog():
    c = make()
    c.record("trevor", T)
    c.record("trevor", T + 10)
    d = make()
    d.load(c.state(), T + 100)
    ev(d, T + 100, down())
    assert ev(d, T + 2000, down())["trevor"].exhausted
    e = make()
    e.load({"history": {"trevor": [T + 99999], "nope": [T], "bad": "x"}}, T)         # future times are clamped to now
    assert e.state()["history"] == {"trevor": [T]}
    e.load("junk", T)
    assert e.state() == {"history": {}}


# ---------------- the loop ----------------

@pytest.fixture(scope="module")
def wd():
    with patch("logging.handlers.RotatingFileHandler", lambda *a, **k: logging.NullHandler()):
        import watchdog
    return watchdog


class Stop(Exception):
    pass


def loop(wd, tmp_path, cycles, running_by_cycle, live=False, api_down_at=None, restart_ok=True):
    """Run the real loop with a healthy TravelNet and a scripted probe. Returns (pushes, restarts, status)."""
    import observer as obs
    clock = {"t": 1_800_000_000.0, "cycle": 0}
    pushes, restarts, status = [], [], {}

    def sleep(_):
        clock["cycle"] += 1
        clock["t"] += 60
        if clock["cycle"] >= cycles:
            raise Stop

    def probe():
        c = clock["cycle"]
        running = running_by_cycle(c)
        return {"schema": 1, "generated_at": clock["t"], "mounts": {}, "backup": {}, "running": running}

    def restart(name):
        restarts.append((clock["cycle"], name))
        return restart_ok, "stub"

    def api():
        down = api_down_at is not None and clock["cycle"] >= api_down_at
        return (not down), "stub"

    sp = str(tmp_path / "s.json")
    patches = {
        "time": types.SimpleNamespace(time=lambda: clock["t"], sleep=sleep, monotonic=lambda: clock["t"]),
        "STATE_PATH": sp, "INCIDENT_LOG_PATH": sp + ".i", "INCIDENT_OPEN_PATH": sp + ".o", "last_manual_action": lambda: {},
        "start_server": lambda: None, "check_internet": lambda: (True, "ok"), "check_lan_ping": lambda: (True, "ok"),
        "check_tailscale_ping": lambda: (True, "ok"), "check_api": api, "check_shelly": lambda: (True, "ok"),
        "check_cloudflare": lambda: (True, "ok"), "check_ssh": lambda: (True, True, "stub"),
        "check_prefect_server": lambda: (True, "ok"), "check_prefect_serve": lambda: (True, "ok"),
        "check_prefect_recent_flow": lambda: (True, "ok"), "check_cert_expiry": lambda: [],
        "mirror_travelnet_logs": lambda: None, "push_heartbeat": lambda *a, **k: None,
        "update_watchdog_state": lambda **k: status.update(k), "notify": lambda t, b, *a, **k: pushes.append((t, b)),
        "_push_to_pico": lambda *a, **k: None, "_push_maintenance_to_pico": lambda *a, **k: None,
        "is_maintenance_mode": lambda: False, "is_maintenance_forced": lambda: False,
        "clear_maintenance_mode": lambda: None, "shelly_power_cycle": lambda: (True, "stub"),
        "ssh_restart_docker": lambda: (True, "stub"), "ssh_reboot_travelnet": lambda: (True, "stub"),
        "gate_restart_api": lambda: (True, "stub"), "gate_restart_stack": lambda: (True, "stub"),
        "gate_reboot": lambda: (True, "stub"), "gate_restart_container": restart,
        "ACTION_MODE": "live" if live else "shadow", "CONTAINER_RECOVERY": "live" if live else "shadow",
    }
    ctxs = [patch.object(wd, k, v) for k, v in patches.items()]
    ctxs.append(patch.object(obs, "_DEFAULT_FETCH_PROBE", probe))
    for c in ctxs:
        c.start()
    try:
        with pytest.raises(Stop):
            wd.run()
    finally:
        for c in ctxs:
            c.stop()
    return pushes, restarts, status


def trevor_down_from(n):
    return lambda c: (ALL if c < n else down())


def test_loop_in_shadow_says_what_it_would_do_and_does_nothing(wd, tmp_path):
    pushes, restarts, status = loop(wd, tmp_path, 60, trevor_down_from(6), live=False)
    assert restarts == []
    shadow = [b for t, b in pushes if "shadow" in t and "trevor" in b]
    assert len(shadow) == 1 and "Would restart container trevor" in shadow[0]       # once per episode, not every cycle
    assert status["container_recovery"]["mode"] == "shadow"


def test_loop_live_restarts_once_then_respects_the_cooldown_and_budget(wd, tmp_path):
    pushes, restarts, status = loop(wd, tmp_path, 120, trevor_down_from(6), live=True)
    names = [n for _, n in restarts]
    assert names and set(names) == {"trevor"} and len(names) == 2             # the budget: 2 per 6 h
    assert restarts[1][0] - restarts[0][0] >= 20                              # at least the 20 min cooldown apart
    assert any("Container keeps failing" in b and "trevor" in b for _, b in pushes)
    assert status["container_recovery"]["restarts"] == {"trevor": 2}
    assert any("Restarting container trevor" in b for _, b in pushes)


def test_loop_never_restarts_a_container_while_the_api_is_down(wd, tmp_path):
    _, restarts, _ = loop(wd, tmp_path, 60, trevor_down_from(6), live=True, api_down_at=10)
    assert restarts == []                                                      # down 15 min only after the API went down


def test_loop_a_failed_restart_is_reported_and_counts_toward_the_budget(wd, tmp_path):
    pushes, restarts, _ = loop(wd, tmp_path, 120, trevor_down_from(6), live=True, restart_ok=False)
    assert len(restarts) == 2 and any("failed" in b for _, b in pushes)


def test_loop_a_container_that_comes_back_needs_no_restart(wd, tmp_path):
    back = lambda c: (down() if 6 <= c < 14 else ALL)                          # down 8 minutes, back before the grace
    pushes, restarts, _ = loop(wd, tmp_path, 60, back, live=True)
    assert restarts == [] and not any("trevor" in b and "Restart" in b for _, b in pushes)


# ---------------- the drill ----------------

def test_the_drill_replays_every_container_scenario_without_surprises():
    import ladder_drill as d
    out = {name: d.replay_container(**kw) for name, kw in d.CONTAINER_SCENARIOS.items()}
    assert len(out["container: trevor down, host fine"]) == 1 and "restart trevor" in out["container: trevor down, host fine"][0]
    for name in ("container: host overloaded", "container: storage trouble", "container: TravelNet down too (ladder)"):
        assert len(out[name]) == 1 and out[name][0].lstrip().split(": ", 1)[1].startswith("WITHHELD"), name
    restarts = [l for l in out["container: restarts never help"] if "restart trevor" in l]
    assert len(restarts) == 2 and any("BUDGET SPENT" in l for l in out["container: restarts never help"])
    assert "nothing" in out["container: Docker brings it back at 10 m"][0]
