"""The control routes (actions, maintenance) and the log routes need the control token; status stays open."""
import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest.mock import patch

import pytest

import server

TOKEN = "correct-horse-battery-staple"


@pytest.fixture
def base(tmp_path):
    log = tmp_path / "watchdog.log"
    log.write_text("one\ntwo\n")
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    with patch.object(server, "WATCHDOG_ADMIN_TOKEN", TOKEN), patch.object(server, "_LOG_PATH", str(log)), \
         patch.object(server, "set_maintenance_mode") as set_m, patch.object(server, "clear_maintenance_mode") as clear_m, \
         patch.object(server, "_run_action") as run_action:
        yield f"http://127.0.0.1:{httpd.server_port}", set_m, clear_m, run_action
    httpd.shutdown()


def call(url, method="GET", token=None):
    req = urllib.request.Request(url, method=method, data=b"" if method in ("POST", "DELETE") else None)
    if token is not None:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


PROTECTED = [("POST", "/maintenance"), ("POST", "/maintenance?force=1"), ("DELETE", "/maintenance"),
             ("POST", "/action/power-cycle?confirm=yes"), ("POST", "/action/shutdown-pc?confirm=yes"),
             ("GET", "/logs"), ("GET", "/logs/watchdog"), ("GET", "/logs/travelnet")]


@pytest.mark.parametrize("method,path", PROTECTED)
def test_no_token_is_refused_and_nothing_runs(base, method, path):
    url, set_m, clear_m, run_action = base
    assert call(url + path, method)[0] == 401
    set_m.assert_not_called(); clear_m.assert_not_called(); run_action.assert_not_called()


@pytest.mark.parametrize("method,path", PROTECTED)
def test_wrong_token_is_refused(base, method, path):
    url, set_m, clear_m, run_action = base
    assert call(url + path, method, token="wrong")[0] == 401
    set_m.assert_not_called(); clear_m.assert_not_called(); run_action.assert_not_called()


def test_right_token_runs_maintenance_and_serves_logs(base):
    url, set_m, clear_m, _ = base
    assert call(url + "/maintenance", "POST", TOKEN)[0] == 200
    set_m.assert_called_once()
    assert call(url + "/maintenance", "DELETE", TOKEN)[0] == 200
    clear_m.assert_called_once()
    status, body = call(url + "/logs?n=1", token=TOKEN)
    assert status == 200 and json.loads(body)["lines"] == ["two"]


def test_right_token_still_needs_confirm_for_actions(base):
    url, *_ = base
    assert call(url + "/action/power-cycle", "POST", TOKEN)[0] == 400


def test_unset_token_refuses_instead_of_opening_the_routes(base):
    url, set_m, *_ = base
    with patch.object(server, "WATCHDOG_ADMIN_TOKEN", ""):
        assert call(url + "/maintenance", "POST", "")[0] == 503
        assert call(url + "/logs")[0] == 503
    set_m.assert_not_called()


def test_the_page_status_and_heartbeat_stay_open(base):
    url, *_ = base
    assert call(url + "/")[0] == 200
    assert call(url + "/heartbeat")[0] == 200
