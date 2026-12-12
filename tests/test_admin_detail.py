"""The admin page's detail routes need the control token, are read-only, and never show secrets."""
import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest.mock import patch

import pytest

import history
import server

TOKEN = "correct-horse-battery-staple"


@pytest.fixture
def base(tmp_path):
    inc = tmp_path / "incidents.jsonl"
    inc.write_text(json.dumps({"start": 1, "end": 5, "duration_s": 4, "signals": ["api"], "actions": []}) + "\n")
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    h = history.History(str(tmp_path / "h.jsonl"))
    h.observe(1000.0, {"api": False})
    with patch.object(server, "WATCHDOG_ADMIN_TOKEN", TOKEN), patch.object(server, "INCIDENT_LOG_PATH", str(inc)), \
         patch.object(server, "INCIDENT_OPEN_PATH", str(tmp_path / "open.json")), patch.object(history, "HISTORY", h):
        yield f"http://127.0.0.1:{httpd.server_port}"
    httpd.shutdown()


def call(url, token=None):
    req = urllib.request.Request(url)
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


@pytest.mark.parametrize("path", ["/history", "/incidents", "/self", "/settings"])
def test_detail_routes_need_the_token(base, path):
    assert call(base + path)[0] == 401
    assert call(base + path, "wrong")[0] == 401
    assert call(base + path, TOKEN)[0] == 200


def test_history_incidents_self_and_settings_shapes(base):
    code, body = call(base + "/history?hours=999999", TOKEN)
    assert body["hours"] == 336 and any(e["s"] == "api" for e in body["events"])
    assert call(base + "/history?hours=abc", TOKEN)[1]["hours"] == 24
    assert call(base + "/incidents?n=5", TOKEN)[1]["incidents"][0]["signals"] == ["api"]
    assert "uptime_s" in call(base + "/self", TOKEN)[1]
    settings = call(base + "/settings", TOKEN)[1]["settings"]
    assert "ACTION_MODE" in settings and "test-admin-token" not in json.dumps(settings)


def test_routes_are_get_only(base):
    req = urllib.request.Request(base + "/history", method="POST", data=b"")
    req.add_header("Authorization", f"Bearer {TOKEN}")
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(req, timeout=5)
    assert e.value.code == 404
