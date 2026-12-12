"""Approve-from-phone: one-time signed links, the /approve route, and what the loop does with an approval."""
import json
import threading
import urllib.error
import urllib.request

import pytest

import approvals
from approvals import ApprovalStore, RESTART_CONTAINER, RESTART_STACK, REBOOT_GRACEFUL, SELFTEST

NOW = 1_800_000_000.0


def store(**kw):
    return ApprovalStore(approvals.derive_key("admin-token"), **kw)


# ---------------- the store ----------------

def test_disabled_without_a_key_and_only_allowed_actions():
    assert ApprovalStore(None).propose(RESTART_STACK, "", "x", NOW) is None
    s = store()
    for bad in ("power_cycle", "rm -rf", ""):
        assert s.propose(bad, "", "x", NOW) is None


def test_the_admin_token_is_not_the_signing_key():
    assert approvals.derive_key("t") != b"t" and approvals.derive_key("t") == approvals.derive_key("t")
    assert approvals.derive_key("t") != approvals.derive_key("u")


def test_a_valid_signature_approves_once():
    s = store()
    p = s.propose(RESTART_CONTAINER, "trevor", "trevor keeps failing", NOW)
    sig = s.sign(p)
    assert s.approve(p.id, sig, NOW + 5) == (200, "approved: restart container trevor")
    assert s.approve(p.id, sig, NOW + 6)[0] == 410                       # a link works once
    assert [x.id for x in s.take_approved(NOW + 7)] == [p.id]
    assert s.take_approved(NOW + 8) == []                                # and is taken once


def test_signature_binds_action_target_and_expiry():
    s, other = store(), ApprovalStore(approvals.derive_key("different-token"))
    p = s.propose(RESTART_CONTAINER, "trevor", "x", NOW)
    assert other.sign(p) != s.sign(p)                                    # a different key cannot forge it
    q = s.propose(RESTART_STACK, "", "y", NOW)
    assert s.sign(p) != s.sign(q)
    assert s.approve(q.id, s.sign(p), NOW)[0] == 403                     # one proposal's signature never approves another


def test_wrong_unknown_and_expired_are_refused():
    s = store(ttl_s=600)
    p = s.propose(REBOOT_GRACEFUL, "", "x", NOW)
    assert s.approve("nope", "x", NOW)[0] == 404
    assert s.approve(p.id, "00" * 16, NOW)[0] == 403 and s.approve(p.id, "", NOW)[0] == 403
    assert s.approve(p.id, s.sign(p), NOW + 600)[0] == 410               # exactly at expiry is too late
    assert s.take_approved(NOW + 601) == []


def test_a_few_wrong_guesses_kill_the_proposal():
    s = store()
    p = s.propose(RESTART_STACK, "", "x", NOW)
    for _ in range(approvals.MAX_BAD_ATTEMPTS):
        assert s.approve(p.id, "bad", NOW)[0] == 403
    assert s.approve(p.id, s.sign(p), NOW)[0] == 410                     # even the right signature is now refused


def test_no_duplicate_while_open_and_no_nagging_after_expiry():
    s = store(ttl_s=600, repropose_after_s=3600)
    assert s.propose(RESTART_CONTAINER, "trevor", "x", NOW)
    assert s.propose(RESTART_CONTAINER, "trevor", "x", NOW + 1) is None   # already pending
    assert s.propose(RESTART_CONTAINER, "constellation", "x", NOW + 1)    # a different target is separate
    assert s.propose(RESTART_CONTAINER, "trevor", "x", NOW + 1000) is None   # expired, but not re-asked for an hour
    assert s.propose(RESTART_CONTAINER, "trevor", "x", NOW + 3700)


def test_open_proposals_are_capped():
    s = store(max_pending=2)
    assert s.propose(RESTART_CONTAINER, "a", "x", NOW) and s.propose(RESTART_CONTAINER, "b", "x", NOW)
    assert s.propose(RESTART_CONTAINER, "c", "x", NOW) is None


def test_selftest_can_be_asked_again_straight_after():
    s = store(ttl_s=600)
    p = s.propose(SELFTEST, "", "t", NOW)
    s.approve(p.id, s.sign(p), NOW)
    s.take_approved(NOW)
    assert s.propose(SELFTEST, "", "t", NOW + 1)


def test_status_never_contains_the_signature():
    s = store()
    p = s.propose(RESTART_STACK, "", "x", NOW)
    assert s.sign(p) not in json.dumps(s.status(NOW))


# ---------------- the HTTP route ----------------

@pytest.fixture
def http(monkeypatch):
    import config
    import server
    s = store()
    monkeypatch.setattr(approvals, "STORE", s)
    monkeypatch.setattr(config, "APPROVALS", "live")
    monkeypatch.setattr(server, "WATCHDOG_ADMIN_TOKEN", "admin-token")
    srv = server.BoundedThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"

    def post(path, token=None):
        req = urllib.request.Request(base + path, method="POST", data=b"")
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")
    yield s, post
    srv.shutdown()
    srv.server_close()


def test_route_approves_with_the_signature_and_needs_no_admin_token(http):
    import time
    s, post = http
    p = s.propose(RESTART_CONTAINER, "trevor", "x", time.time())
    assert post(f"/approve/{p.id}?sig=bad")[0] == 403
    code, body = post(f"/approve/{p.id}?sig={s.sign(p)}")
    assert code == 200 and body["status"] == "approved"
    assert post(f"/approve/{p.id}?sig={s.sign(p)}")[0] == 410
    assert post("/approve/unknown?sig=x")[0] == 404


def test_route_refuses_in_shadow_mode(http, monkeypatch):
    import config, time
    s, post = http
    monkeypatch.setattr(config, "APPROVALS", "shadow")
    p = s.propose(RESTART_STACK, "", "x", time.time())
    assert post(f"/approve/{p.id}?sig={s.sign(p)}")[0] == 503
    assert s.take_approved(time.time()) == []


def test_the_test_route_needs_the_admin_token_and_proposes_only_a_selftest(http):
    s, post = http
    assert post("/approvals/test")[0] == 401
    assert post("/approvals/test", "wrong")[0] == 401
    assert post("/approvals/test", "admin-token")[0] == 200
    import time
    assert [x["action"] for x in s.status(time.time())] == [SELFTEST]
    assert post("/approvals/test", "admin-token")[0] == 409              # one open at a time


def test_the_admin_routes_still_refuse_a_signature(http):
    import time
    s, post = http
    p = s.propose(RESTART_STACK, "", "x", time.time())
    assert post(f"/action/restart-docker?confirm=yes&sig={s.sign(p)}")[0] == 401
