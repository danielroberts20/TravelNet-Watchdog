"""The allowed Tailscale login may use the protected routes without the token, but only through the local Serve proxy."""
import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest.mock import patch

import pytest

import actionlog
import history
import server

TOKEN = "correct-horse-battery-staple"
LOGIN = "owner@example.test"


@pytest.fixture
def base(tmp_path):
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    log = actionlog.ActionLog(str(tmp_path / "a.jsonl"))
    with patch.object(server, "WATCHDOG_ADMIN_TOKEN", TOKEN), patch.object(server, "ADMIN_TAILSCALE_LOGIN", LOGIN), \
         patch.object(actionlog, "LOG", log), patch.object(history, "HISTORY", history.History(None)), \
         patch.object(server, "set_maintenance_mode"), patch.object(server, "_run_action"), \
         patch.dict(server._last_started, {}, clear=True):
        yield f"http://127.0.0.1:{httpd.server_port}", log
    httpd.shutdown()


def call(url, method="GET", headers=None):
    req = urllib.request.Request(url, method=method, data=b"" if method in ("POST", "DELETE") else None)
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def test_the_allowed_login_through_the_local_proxy_is_let_in(base):
    url, _ = base
    assert call(url + "/self", headers={"Tailscale-User-Login": LOGIN})[0] == 200
    assert call(url + "/self", headers={"Tailscale-User-Login": LOGIN.upper()})[0] == 200      # logins are not case-sensitive


@pytest.mark.parametrize("headers", [{}, {"Tailscale-User-Login": "someone@else.test"}, {"Tailscale-User-Login": ""}])
def test_anyone_else_is_refused(base, headers):
    url, _ = base
    assert call(url + "/self", headers=headers)[0] == 401
    assert call(url + "/action/wake-pc?confirm=yes", "POST", headers=headers)[0] == 401


def test_a_forged_header_from_another_address_is_ignored(base):
    url, _ = base
    with patch.object(server.Handler, "_peer_ip", lambda self: "192.168.0.50"):
        assert call(url + "/self", headers={"Tailscale-User-Login": LOGIN})[0] == 401
        assert call(url + "/self", headers={"Authorization": f"Bearer {TOKEN}"})[0] == 200        # the token still works


def test_the_feature_is_off_unless_a_login_is_configured(base):
    url, _ = base
    with patch.object(server, "ADMIN_TAILSCALE_LOGIN", ""):
        assert call(url + "/self", headers={"Tailscale-User-Login": LOGIN})[0] == 401
        assert call(url + "/whoami", headers={"Tailscale-User-Login": LOGIN})[1] == {"tailscale": False, "login": None}


def test_the_token_still_works_and_is_recorded_as_the_token(base):
    url, log = base
    assert call(url + "/action/wake-pc?confirm=yes", "POST", headers={"Authorization": f"Bearer {TOKEN}"})[0] == 200
    assert log.recent(1)[0]["via"] == "token"


def test_an_action_by_the_login_is_audited_with_who(base):
    url, log = base
    assert call(url + "/action/wake-pc?confirm=yes", "POST", headers={"Tailscale-User-Login": LOGIN})[0] == 200
    call(url + "/maintenance", "POST", headers={"Tailscale-User-Login": LOGIN})
    assert [e["via"] for e in log.recent(5)] == ["tailscale:" + LOGIN] * 2


def test_whoami_is_open_and_only_says_how_the_caller_would_be_treated(base):
    url, _ = base
    assert call(url + "/whoami")[1] == {"tailscale": False, "login": None}
    assert call(url + "/whoami", headers={"Tailscale-User-Login": LOGIN})[1] == {"tailscale": True, "login": LOGIN}
    with patch.object(server.Handler, "_peer_ip", lambda self: "192.168.0.50"):
        assert call(url + "/whoami", headers={"Tailscale-User-Login": LOGIN})[1]["tailscale"] is False
