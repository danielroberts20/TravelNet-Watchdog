"""The recovery coordinator: the ledger, one-at-a-time, settling, and the ladder learning from other actors."""
import coordinator as co
from coordinator import Coordinator, RESTART_CONTAINER, RESTART_API, RESTART_STACK, REBOOT, POWER_CYCLE

T = 1_800_000_000.0


def test_an_idle_coordinator_allows_everything():
    c = Coordinator()
    for actor in ("ladder", "container", "approved", "manual"):
        assert c.check(actor, RESTART_STACK, "", T).allow


def test_one_action_at_a_time_and_a_person_is_not_the_exception():
    c = Coordinator()
    e = c.begin("manual", REBOOT, "", T)
    for actor in ("ladder", "container", "approved", "manual"):
        v = c.check(actor, RESTART_CONTAINER, "x", T + 5)
        assert not v.allow and "manual" in v.why and "reboot" in v.why
    c.end(e, True, T + 20)
    assert c.running(T + 21) is None


def test_an_action_that_never_reports_back_does_not_block_forever():
    c = Coordinator()
    c.begin("manual", RESTART_STACK, "", T)
    assert not c.check("ladder", RESTART_STACK, "", T + 60).allow
    assert c.check("ladder", RESTART_STACK, "", T + co.STALE_INFLIGHT_S + 1).allow


def test_container_recovery_waits_while_the_host_settles_after_a_heavy_action():
    c = Coordinator()
    c.record("ladder", RESTART_STACK, "", True, T)
    v = c.check("container", RESTART_CONTAINER, "trevor", T + 60)
    assert not v.allow and "settling" in v.why and "120 s left" in v.why
    assert c.check("container", RESTART_CONTAINER, "trevor", T + 181).allow            # stack settles in 180 s
    c.record("manual", RESTART_CONTAINER, "trevor", True, T + 200)
    assert c.check("container", RESTART_CONTAINER, "constellation", T + 210).allow     # a light action does not hold it


def test_the_ladder_waits_for_someone_elses_action_but_may_escalate_past_it():
    c = Coordinator()
    c.record("manual", RESTART_STACK, "", True, T)
    assert not c.check("ladder", RESTART_API, "", T + 30).allow                         # lighter: wait
    assert not c.check("ladder", RESTART_STACK, "", T + 30).allow                       # same: wait
    assert c.check("ladder", REBOOT, "", T + 30).allow and c.check("ladder", POWER_CYCLE, "", T + 30).allow
    assert c.check("ladder", RESTART_STACK, "", T + 181).allow                          # settled
    c2 = Coordinator()
    c2.record("ladder", RESTART_STACK, "", True, T)
    assert c2.check("ladder", RESTART_STACK, "", T + 30).allow                          # its own cooldowns are the ladder's job


def test_a_persons_action_is_never_held_up_by_settling():
    c = Coordinator()
    c.record("ladder", POWER_CYCLE, "", True, T)
    assert c.check("manual", REBOOT, "", T + 5).allow and c.check("approved", RESTART_STACK, "", T + 5).allow


def test_gate_enforces_in_live_and_only_counts_in_shadow():
    msgs = []
    c = Coordinator()
    c.record("manual", REBOOT, "", True, T)
    assert c.gate("ladder", RESTART_API, "", T + 10, "shadow", msgs.append) is True        # proceeds exactly as before
    assert c.counts == {"deferred": 0, "would_defer": 1} and "SHADOW: would defer" in msgs[-1]
    assert c.gate("ladder", RESTART_API, "", T + 10, "live", msgs.append) is False
    assert c.counts == {"deferred": 1, "would_defer": 1} and "deferred ladder" in msgs[-1]
    assert c.last_deferred["enforced"] is True and c.gate("ladder", POWER_CYCLE, "", T + 10, "live") is True


def test_foreign_actions_are_handed_to_the_loop_once_and_the_ladders_own_are_not():
    c = Coordinator()
    c.record("ladder", RESTART_API, "", True, T)
    c.record("manual", REBOOT, "", True, T + 10)
    c.record("approved", RESTART_STACK, "", False, T + 20)
    got = c.take_foreign()
    assert [(e.actor, e.action) for e in got] == [("manual", REBOOT), ("approved", RESTART_STACK)]
    assert c.take_foreign() == []


def test_view_is_json_safe_and_bounded():
    import json
    c = Coordinator(size=3)
    for i in range(10):
        c.record("manual", RESTART_CONTAINER, f"c{i}", True, T + i)
    c.begin("ladder", REBOOT, "", T + 20)
    v = c.view(T + 25, "shadow")
    json.dumps(v)
    assert len(v["recent"]) == 3 and v["in_flight"] == {"actor": "ladder", "action": "reboot", "target": ""}
    assert v["mode"] == "shadow" and v["counts"] == {"deferred": 0, "would_defer": 0}


# ---------------- the manual buttons ----------------

import json
import threading
import time
import urllib.error
import urllib.request

import pytest


@pytest.fixture
def http(monkeypatch):
    import config
    import server
    monkeypatch.setattr(co, "COORD", Coordinator())
    monkeypatch.setattr(server, "WATCHDOG_ADMIN_TOKEN", "tok")
    monkeypatch.setattr(server, "_last_started", {})
    ran = []
    monkeypatch.setattr(server, "_ACTION_MAP", {"restart-docker": ("restart-docker", lambda: (ran.append(1) or (True, "fake")))})
    monkeypatch.setattr(server, "_notify", lambda *a, **k: None)
    srv = server.BoundedThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"

    def post(path):
        req = urllib.request.Request(base + path, method="POST", data=b"", headers={"Authorization": "Bearer tok"})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")
    yield config, post, ran
    srv.shutdown()
    srv.server_close()


def test_a_manual_restart_is_recorded_for_the_ladder_to_see(http):
    config, post, ran = http
    code, _ = post("/action/restart-docker?confirm=yes")
    assert code == 200
    for _ in range(50):
        if ran and co.COORD.take_foreign():
            break
        time.sleep(0.05)
    else:
        raise AssertionError("the manual action was not recorded")
    assert co.COORD.view(time.time(), "shadow")["recent"][0]["actor"] == "manual"


def test_live_refuses_a_manual_restart_while_another_action_is_running_shadow_does_not(http, monkeypatch):
    config, post, ran = http
    co.COORD.begin("ladder", REBOOT, "", time.time())
    monkeypatch.setattr(config, "COORDINATOR", "shadow")
    assert post("/action/restart-docker?confirm=yes")[0] == 200                      # shadow: unchanged behaviour
    for _ in range(50):
        if ran:
            break
        time.sleep(0.05)
    monkeypatch.setattr(co.COORD, "_inflight", co.COORD.begin("ladder", REBOOT, "", time.time()))
    monkeypatch.setattr(config, "COORDINATOR", "live")
    monkeypatch.setattr("server._last_started", {})
    code, body = post("/action/restart-docker?confirm=yes")
    assert code == 409 and "ladder" in body["error"] and "reboot" in body["error"]
