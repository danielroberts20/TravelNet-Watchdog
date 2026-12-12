"""The audit trail: manual actions and maintenance changes are recorded with the caller, refusals too, and it never raises."""
import json
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest.mock import patch

import pytest

import actionlog
import server

TOKEN = "correct-horse-battery-staple"


def test_record_recent_and_trim(tmp_path):
    log = actionlog.ActionLog(str(tmp_path / "a.jsonl"), max_records=3)
    for i in range(5):
        log.record({"t": i, "event": "action", "name": f"n{i}"})
    assert [e["name"] for e in log.recent(10)] == ["n4", "n3", "n2"]


def test_record_never_raises():
    actionlog.ActionLog("/nonexistent-dir/a.jsonl").record({"t": 1})
    actionlog.ActionLog(None).record({"t": 1})


@pytest.fixture
def base(tmp_path):
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    log = actionlog.ActionLog(str(tmp_path / "a.jsonl"))
    with patch.object(server, "WATCHDOG_ADMIN_TOKEN", TOKEN), patch.object(actionlog, "LOG", log), \
         patch.object(server, "set_maintenance_mode"), patch.object(server, "clear_maintenance_mode"), \
         patch.dict(server._last_started, {}, clear=True), patch.object(server, "_run_action") as run:
        yield f"http://127.0.0.1:{httpd.server_port}", log, run
    httpd.shutdown()


def call(url, method="GET", token=TOKEN):
    req = urllib.request.Request(url, method=method, data=b"" if method in ("POST", "DELETE") else None)
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def test_started_action_is_recorded_with_the_caller(base):
    url, log, run = base
    assert call(url + "/action/wake-pc?confirm=yes", "POST")[0] == 200
    e = log.recent(1)[0]
    assert (e["event"], e["name"], e["status"], e["ip"]) == ("action", "wake-pc", "started", "127.0.0.1")


def test_a_cooling_down_action_is_refused_and_recorded(base):
    url, log, run = base
    assert call(url + "/action/power-cycle?confirm=yes", "POST")[0] == 200
    assert call(url + "/action/power-cycle?confirm=yes", "POST")[0] == 429
    assert [e["status"] for e in log.recent(5)] == ["refused", "started"]


def test_unauthorised_and_unconfirmed_requests_leave_no_trace(base):
    url, log, run = base
    assert call(url + "/action/wake-pc?confirm=yes", "POST", token="wrong")[0] == 401
    assert call(url + "/action/wake-pc", "POST")[0] == 400
    assert log.recent(5) == []


def test_maintenance_changes_are_recorded(base):
    url, log, run = base
    call(url + "/maintenance", "POST"); call(url + "/maintenance?force=1", "POST"); call(url + "/maintenance", "DELETE")
    assert [e["status"] for e in log.recent(5)] == ["off", "forced", "on"]


def test_actions_route_lists_cooldowns_and_the_log_route_needs_the_token(base):
    url, log, run = base
    assert call(url + "/actions", token=None)[0] == 401 and call(url + "/actions/log", token=None)[0] == 401
    call(url + "/action/reboot-travelnet?confirm=yes", "POST")
    acts = {a["key"]: a for a in call(url + "/actions")[1]["actions"]}
    assert acts["reboot-travelnet"]["cooldown_left_s"] > 0 and acts["wake-pc"]["cooldown_left_s"] == 0
    assert acts["power-cycle"]["risk"] == "production" and acts["wake-pc"]["risk"] == "pc"
    assert call(url + "/actions/log")[1]["entries"][0]["name"] == "reboot-travelnet"


def test_run_action_records_the_outcome(tmp_path):
    log = actionlog.ActionLog(str(tmp_path / "a.jsonl"))
    with patch.object(actionlog, "LOG", log), patch.object(server, "_notify"):
        server._run_action("wake-pc", lambda: (True, "sent"))
        server._run_action("wake-pc", lambda: (False, "boom"))
    assert [(e["status"], e["detail"]) for e in log.recent(5)] == [("failed", "boom"), ("ok", "sent")]
