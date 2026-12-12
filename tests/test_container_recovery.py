"""Per-container recovery: the rules, the shadow default, and how the real loop carries them."""
import logging
import types
from unittest.mock import patch

import pytest

import approvals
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


def loop(wd, tmp_path, cycles, running_by_cycle, live=False, api_down_at=None, restart_ok=True, extra=None):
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
        "notify_with_actions": lambda *a, **k: None,
    }
    patches.update(extra or {})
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


# ---------------- approve-from-phone in the loop ----------------

def test_loop_budget_spent_proposes_a_restart_but_sends_no_button_in_shadow(wd, tmp_path):
    buttons = []
    pushes, restarts, status = loop(wd, tmp_path, 120, trevor_down_from(6), live=True,
                                    extra={"APPROVALS": "shadow", "notify_with_actions": lambda *a: buttons.append(a)})
    assert buttons == []
    assert sum("Would ask you to approve: restart container trevor" in b for _, b in pushes) == 1       # once, not every cycle
    assert [x["action"] for x in status["approvals"]["pending"]] == ["restart_container"]
    assert status["approvals"]["mode"] == "shadow"


def test_loop_budget_spent_sends_one_approve_button_in_live(wd, tmp_path):
    buttons = []
    pushes, restarts, status = loop(wd, tmp_path, 120, trevor_down_from(6), live=True,
                                    extra={"APPROVALS": "live", "APPROVAL_BASE_URL": "http://wd.example:9001",
                                           "notify_with_actions": lambda *a: buttons.append(a)})
    assert len(buttons) == 1
    title, body, actions = buttons[0]
    assert "restart container trevor" in body and len(actions) == 1
    a = actions[0]
    assert a["url"].startswith("http://wd.example:9001/approve/") and "?sig=" in a["url"]
    assert a["urlBackgroundOptions"] == {"httpMethod": "POST"} and a["keepNotification"] is False
    assert status["approvals"]["mode"] == "live"
    assert a["url"].split("sig=")[1] not in str(status["approvals"])           # the signature never reaches /status


def test_loop_runs_an_approved_action_once_and_reports_it(wd, tmp_path):
    import time as _t
    ran, pushes_local = [], []
    st = approvals.ApprovalStore(approvals.derive_key("test-admin-token"))

    def fake_gate_ping():
        ran.append("ping")
        return True, "ok"
    state = {"done": False}

    def notify_actions(title, body, actions):
        if not state["done"]:                                                 # the "phone" taps Approve straight away
            state["done"] = True
            url = actions[0]["url"]
            pid, sig = url.rsplit("/", 1)[1].split("?sig=")
            code, _ = approvals.STORE.approve(pid, sig, loop_clock())
            ran.append(f"tap:{code}")
    loop_clock = lambda: 1_800_000_000.0 + 60 * 60
    pushes, restarts, status = loop(wd, tmp_path, 120, trevor_down_from(6), live=True,
                                    extra={"APPROVALS": "live", "APPROVAL_BASE_URL": "http://wd.example:9001",
                                           "notify_with_actions": notify_actions,
                                           "gate_ping": fake_gate_ping})
    assert "tap:200" in ran
    assert [n for _, n in restarts].count("trevor") == 3                       # 2 automatic + the approved one
    assert any("Approved: restart container trevor" in b for _, b in pushes)
    assert any("restart container trevor: done" in b for _, b in pushes)


# ---------------- the two helpers, directly ----------------

def make_store():
    return approvals.ApprovalStore(approvals.derive_key("t"))


def test_propose_in_shadow_describes_and_in_live_adds_one_button(wd):
    pushes, buttons = [], []
    push = lambda t, b: pushes.append((t, b))
    push_a = lambda t, b, a: buttons.append((t, b, a))
    s1 = make_store()
    assert wd._propose("restart_stack", "", "r", T, push, push_a, store=s1, mode="shadow", base_url="http://x") is not None
    assert pushes and "shadow" in pushes[0][0] and buttons == []
    s2 = make_store()
    pushes.clear()
    assert wd._propose("restart_stack", "", "r", T, push, push_a, store=s2, mode="live", base_url="") is not None
    assert pushes and buttons == []                                           # live but no address: still no button
    s3 = make_store()
    pushes.clear()
    p = wd._propose("restart_stack", "", "r", T, push, push_a, store=s3, mode="live", base_url="http://x:1")
    assert pushes == [] and len(buttons) == 1 and p.id in buttons[0][2][0]["url"]
    assert wd._propose("restart_stack", "", "r", T + 1, push, push_a, store=s3, mode="live", base_url="http://x:1") is None
    assert len(buttons) == 1                                                  # no second push for the same open proposal


def test_approved_actions_run_only_in_live_only_for_allowed_targets_and_once(wd):
    pushes, calls = [], []
    push = lambda t, b: pushes.append((t, b))
    fns = {"restart_container": lambda n: (calls.append(("c", n)) or (True, "ok")), "restart_stack": lambda: (calls.append("s") or (True, "ok")),
           "reboot_graceful": lambda: (calls.append("r") or (True, "ok")), "selftest": lambda: (calls.append("t") or (True, "pong"))}
    for mode, expect in (("shadow", []), ("live", ["s"])):
        calls.clear()
        s = make_store()
        p = s.propose("restart_stack", "", "r", T)
        s.approve(p.id, s.sign(p), T + 1)
        assert wd._approvals_step(T + 2, push, store=s, mode=mode, fns=fns) == (None if not expect else "approved:restart_stack")
        assert calls == expect
        assert wd._approvals_step(T + 3, push, store=s, mode=mode, fns=fns) is None      # taken once
    s = make_store()
    p = s.propose("restart_container", "prefect-server", "r", T)                 # not a container the Watchdog may restart
    s.approve(p.id, s.sign(p), T + 1)
    calls.clear()
    assert wd._approvals_step(T + 2, push, store=s, mode="live", fns=fns, container_names=["trevor"]) is None
    assert calls == [] and any("Refused" in b for _, b in pushes)


def test_the_signature_is_never_logged(wd, caplog):
    caplog.set_level(logging.DEBUG)
    s = make_store()
    pushes = []
    p = wd._propose("restart_stack", "", "r", T, lambda t, b: pushes.append(b), lambda t, b, a: None, store=s, mode="live", base_url="http://x:1")
    sig = s.sign(p)
    s.approve(p.id, sig, T + 1)
    wd._approvals_step(T + 2, lambda t, b: pushes.append(b), store=s, mode="live", fns={"restart_stack": lambda: (True, "ok")})
    assert sig not in caplog.text and not any(sig in b for b in pushes)


def test_a_proposal_made_by_the_test_route_is_announced_once_with_a_button(wd):
    pushes, buttons = [], []
    s = make_store()
    p = s.propose("selftest", "", "end-to-end test", T)                       # what POST /approvals/test does: no push of its own
    assert pushes == [] and buttons == []
    args = dict(store=s, mode="live", fns={"selftest": lambda: (True, "pong")}, push_actions=lambda t_, b, a: buttons.append(a), base_url="http://x:1")
    wd._approvals_step(T + 1, lambda t_, b: pushes.append(b), **args)
    assert len(buttons) == 1 and p.id in buttons[0][0]["url"]
    wd._approvals_step(T + 2, lambda t_, b: pushes.append(b), **args)
    assert len(buttons) == 1                                                  # not announced twice
    s.approve(p.id, s.sign(p), T + 3)
    assert wd._approvals_step(T + 4, lambda t_, b: pushes.append(b), **args) == "approved:selftest"
    assert any("run a harmless self-test (gate ping): done" in b for b in pushes)


def test_a_test_route_proposal_in_shadow_is_described_not_buttoned(wd):
    pushes, buttons = [], []
    s = make_store()
    s.propose("selftest", "", "end-to-end test", T)
    wd._approvals_step(T + 1, lambda t_, b: pushes.append(b), store=s, mode="shadow", push_actions=lambda *a: buttons.append(a), base_url="http://x:1")
    assert buttons == [] and any("Would ask you to approve" in b for b in pushes)


# ---------------- the coordinator in the loop ----------------

def _cycle_of(wd):
    return round((wd.time.time() - 1_800_000_000.0) / 60)


def test_loop_container_restart_waits_for_a_reboot_someone_else_just_did_in_live_only(wd, tmp_path):
    import coordinator
    _, base, _ = loop(wd, tmp_path / "a", 80, trevor_down_from(6), live=True, extra={"COORDINATOR": "live"})
    first = base[0][0]

    def run(mode, sub):
        def api():
            if _cycle_of(wd) == first - 1:                                  # the owner reboots the Pi one cycle before the restart
                coordinator.COORD.record("manual", coordinator.REBOOT, "", True, wd.time.time())
            return True, "ok"
        (tmp_path / sub).mkdir()
        return loop(wd, tmp_path / sub, 80, trevor_down_from(6), live=True, extra={"COORDINATOR": mode, "check_api": api})
    _, shadow, st_shadow = run("shadow", "b")
    _, live, st_live = run("live", "c")
    assert shadow[0][0] == first                                              # shadow: nothing changes
    assert live[0][0] >= first - 1 + 5                                        # live: it waited out the 5 min settle
    assert st_shadow["coordinator"]["counts"]["would_defer"] >= 1 and st_shadow["coordinator"]["counts"]["deferred"] == 0
    assert st_live["coordinator"]["counts"]["deferred"] >= 1 and st_live["coordinator"]["mode"] == "live"


def test_loop_ladder_waits_for_the_owners_restart_in_live_only(wd, tmp_path):
    import coordinator

    def run(mode, sub):
        api_calls, stack_calls, marked = [], [], []

        def api():
            n = _cycle_of(wd)
            if n == 8 and not marked:                                          # the owner restarts the stack just before the ladder would
                marked.append(n)
                coordinator.COORD.record("manual", coordinator.RESTART_STACK, "", True, wd.time.time())
            return (n < 5), "stub"
        (tmp_path / sub).mkdir()
        loop(wd, tmp_path / sub, 30, lambda c: ALL, live=True,
             extra={"COORDINATOR": mode, "check_api": api,
                    "gate_restart_api": lambda: (api_calls.append(_cycle_of(wd)) or (True, "stub")),
                    "gate_restart_stack": lambda: (stack_calls.append(_cycle_of(wd)) or (True, "stub"))})
        return api_calls, stack_calls
    s_api, s_stack = run("shadow", "s")
    l_api, l_stack = run("live", "l")
    assert s_api and s_api[0] <= 9                                             # shadow: the ladder acts when it always did
    assert l_api == []                                                         # live: nothing runs for 3 min after the owner's restart, and by
    assert l_stack and l_stack[0] >= 8 + 3                                     # then its failure count is already at the next rung
    assert s_stack                                                             # (shadow still reaches the same stack rung)


def test_the_coordinator_failing_never_stops_an_action(wd):
    class Broken:
        def gate(self, *a, **k):
            raise RuntimeError("boom")

        def record(self, *a, **k):
            raise RuntimeError("boom")
    assert wd._coord_gate("ladder", "restart_stack", "", 1.0, mode="live", coord=Broken()) is True
    wd._coord_record("ladder", "restart_stack", "", True, 1.0, coord=Broken())        # must not raise
