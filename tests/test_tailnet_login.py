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
READ = "read-only-battery-staple"
LOGIN = "owner@example.test"
PHONE, PHONE6, OTHER = "100.64.0.1", "fd7a:115c:a1e0::1", "100.64.0.9"      # invented tailnet addresses
PAGE = "https://watchdog.example.test"


def via_serve(login=LOGIN, device=PHONE, page=None, **extra):
    """The headers Tailscale Serve sends on; `page` adds what a browser says about the page that made the request."""
    h = {"Tailscale-User-Login": login, "X-Forwarded-For": device, "X-Forwarded-Host": PAGE[len("https://"):]}
    if page:
        h.update({"Origin": page, "Sec-Fetch-Site": "same-origin" if page == PAGE else "cross-site"})
    return {**h, **extra}


@pytest.fixture
def base(tmp_path):
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    log = actionlog.ActionLog(str(tmp_path / "a.jsonl"))
    with patch.object(server, "WATCHDOG_ADMIN_TOKEN", TOKEN), patch.object(server, "ADMIN_TAILSCALE_LOGIN", LOGIN), \
         patch.object(server, "ADMIN_TAILSCALE_DEVICES", f"{PHONE}, {PHONE6}"), patch.object(server, "WATCHDOG_READ_TOKEN", READ), \
         patch.object(actionlog, "LOG", log), patch.object(history, "HISTORY", history.History(None)), \
         patch.object(server, "set_maintenance_mode") as set_m, patch.object(server, "clear_maintenance_mode"), \
         patch.object(server, "_run_action") as run, \
         patch.dict(server._last_started, {}, clear=True):
        log.ran = lambda: run.called or set_m.called       # did any (fake) action or maintenance change happen?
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
    assert call(url + "/self", headers=via_serve())[0] == 200
    assert call(url + "/self", headers=via_serve(LOGIN.upper()))[0] == 200      # logins are not case-sensitive


@pytest.mark.parametrize("headers", [{}, via_serve("someone@else.test"), via_serve("")])
def test_anyone_else_is_refused(base, headers):
    url, _ = base
    assert call(url + "/self", headers=headers)[0] == 401
    assert call(url + "/action/wake-pc?confirm=yes", "POST", headers=headers)[0] == 401


def test_a_forged_header_from_another_address_is_ignored(base):
    url, _ = base
    with patch.object(server.Handler, "_peer_ip", lambda self: "192.168.0.50"):
        assert call(url + "/self", headers=via_serve())[0] == 401
        assert call(url + "/self", headers={"Authorization": f"Bearer {TOKEN}"})[0] == 200        # the token still works


def test_the_feature_is_off_unless_a_login_is_configured(base):
    url, _ = base
    with patch.object(server, "ADMIN_TAILSCALE_LOGIN", ""):
        assert call(url + "/self", headers=via_serve())[0] == 401
        assert call(url + "/whoami", headers=via_serve())[1] == {"tailscale": False, "login": None}


def test_the_token_still_works_and_is_recorded_as_the_token(base):
    url, log = base
    assert call(url + "/action/wake-pc?confirm=yes", "POST", headers={"Authorization": f"Bearer {TOKEN}"})[0] == 200
    assert log.recent(1)[0]["via"] == "token"


def test_an_action_by_the_login_is_audited_with_who(base):
    url, log = base
    assert call(url + "/action/wake-pc?confirm=yes", "POST", headers=via_serve(page=PAGE))[0] == 200
    call(url + "/maintenance", "POST", headers=via_serve(page=PAGE))
    assert [e["via"] for e in log.recent(5)] == ["tailscale:" + LOGIN] * 2


def test_whoami_is_open_and_only_says_how_the_caller_would_be_treated(base):
    url, _ = base
    assert call(url + "/whoami")[1] == {"tailscale": False, "login": None}
    assert call(url + "/whoami", headers=via_serve())[1] == {"tailscale": True, "login": LOGIN}
    with patch.object(server.Handler, "_peer_ip", lambda self: "192.168.0.50"):
        assert call(url + "/whoami", headers=via_serve())[1]["tailscale"] is False


@pytest.mark.parametrize("device", [OTHER, "", "not-an-address", f"{PHONE}, {OTHER}", f"{OTHER}, {PHONE}"])
def test_another_device_of_the_same_login_needs_the_token(base, device):
    url, log = base
    assert call(url + "/self", headers=via_serve(device=device))[0] == 401
    assert call(url + "/action/wake-pc?confirm=yes", "POST", headers=via_serve(device=device, page=PAGE))[0] == 401
    assert call(url + "/whoami", headers=via_serve(device=device))[1] == {"tailscale": False, "login": None}
    assert not log.ran()
    assert call(url + "/self", headers=via_serve(device=device, Authorization=f"Bearer {TOKEN}"))[0] == 200


def test_a_listed_device_is_known_by_either_address(base):
    url, _ = base
    assert call(url + "/self", headers=via_serve(device=PHONE6))[0] == 200
    assert call(url + "/self", headers=via_serve(device="FD7A:115C:A1E0:0:0:0:0:1"))[0] == 200


def test_no_listed_device_means_nobody_is_signed_in_automatically(base):
    url, _ = base
    with patch.object(server, "ADMIN_TAILSCALE_DEVICES", ""):
        assert call(url + "/self", headers=via_serve())[0] == 401


WRITES = [("POST", "/action/wake-pc?confirm=yes"), ("POST", "/maintenance"), ("DELETE", "/maintenance"), ("POST", "/approvals/test")]
ELSEWHERE = [{"Origin": "https://other.example"}, {"Origin": "null"}, {"Origin": PAGE + ".other.example"},
             {"Sec-Fetch-Site": "cross-site"}, {"Sec-Fetch-Site": "same-site"}, {"Origin": PAGE, "Sec-Fetch-Site": "cross-site"}]


@pytest.mark.parametrize("method,path", WRITES)
@pytest.mark.parametrize("said", ELSEWHERE)
def test_a_press_from_another_website_is_refused(base, method, path, said):
    url, log = base
    assert call(url + path, method, headers=via_serve(**said))[0] == 403
    assert call(url + path, method, headers={"Authorization": f"Bearer {TOKEN}", **said})[0] == 403
    assert not log.ran() and log.recent(5) == []


@pytest.mark.parametrize("method,path", WRITES)
def test_the_login_alone_cannot_press_without_the_page(base, method, path):
    url, log = base
    assert call(url + path, method, headers=via_serve())[0] == 403
    assert not log.ran()


def test_the_page_works_with_only_one_of_the_two_browser_headers(base):
    url, _ = base
    assert call(url + "/maintenance", "POST", headers=via_serve(Origin=PAGE))[0] == 200
    assert call(url + "/maintenance", "POST", headers=via_serve(**{"Sec-Fetch-Site": "same-origin"}))[0] == 200


def test_the_page_opened_by_plain_address_works_with_the_token(base):
    url, _ = base
    h = {"Authorization": f"Bearer {TOKEN}", "Origin": url}
    with patch.object(server.Handler, "_peer_ip", lambda self: "192.168.0.50"):
        assert call(url + "/maintenance", "POST", headers=h)[0] == 200
        # a forwarded host is only believed from the local proxy
        assert call(url + "/maintenance", "POST", headers={**h, "Origin": PAGE, "X-Forwarded-Host": PAGE[8:]})[0] == 403


def test_a_script_with_the_token_needs_no_browser_headers(base):
    url, _ = base
    assert call(url + "/maintenance", "POST", headers={"Authorization": f"Bearer {TOKEN}"})[0] == 200
    assert call(url + "/maintenance", "DELETE", headers={"Authorization": f"Bearer {TOKEN}"})[0] == 200


@pytest.mark.parametrize("path", ["/history", "/incidents", "/self", "/settings", "/actions", "/actions/log", "/logs", "/logs/sources"])
def test_the_read_token_can_read(base, path):
    url, _ = base
    assert call(url + path, headers={"Authorization": f"Bearer {READ}"})[0] == 200


@pytest.mark.parametrize("method,path", WRITES)
def test_the_read_token_cannot_change_anything(base, method, path):
    url, log = base
    assert call(url + path, method, headers={"Authorization": f"Bearer {READ}"})[0] == 403
    assert call(url + path, method, headers={"Authorization": f"Bearer {READ}", "Origin": url})[0] == 403
    assert not log.ran()


def test_an_unset_read_token_matches_nothing(base):
    url, _ = base
    with patch.object(server, "WATCHDOG_READ_TOKEN", ""):
        for value in ("Bearer ", "Bearer", "", f"Bearer {READ}"):
            assert call(url + "/self", headers={"Authorization": value})[0] == 401
