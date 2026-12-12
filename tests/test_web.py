"""The admin page is served as fixed static files: only the whitelisted names, with a strict CSP, and no path tricks."""
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

import server


@pytest.fixture
def base():
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_port}"
    httpd.shutdown()


def get(url):
    try:
        with urllib.request.urlopen(url, timeout=5) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


def test_root_serves_the_page_with_a_strict_csp(base):
    code, headers, body = get(base + "/")
    assert code == 200 and b"<title>Watchdog</title>" in body
    assert headers["Content-Type"].startswith("text/html")
    assert "script-src 'self'" in headers["Content-Security-Policy"] and "unsafe-inline" not in headers["Content-Security-Policy"]
    assert headers["X-Content-Type-Options"] == "nosniff"


@pytest.mark.parametrize("name,ctype", [("app.js", "application/javascript"), ("app.css", "text/css")])
def test_assets_are_served(base, name, ctype):
    code, headers, body = get(f"{base}/web/{name}")
    assert code == 200 and headers["Content-Type"].startswith(ctype) and body


@pytest.mark.parametrize("path", ["/web/../server.py", "/web/%2e%2e/server.py", "/web/..%2fserver.py", "/web/.env",
                                  "/web/", "/web/unknown.js", "/web/sub/app.js"])
def test_nothing_else_is_served(base, path):
    code, _, body = get(base + path)
    assert code == 404 and b"WATCHDOG_ADMIN_TOKEN" not in body


def test_page_has_no_inline_script_or_style(base):
    _, _, body = get(base + "/")
    text = body.decode()
    assert "<script>" not in text and "<style" not in text and " style=" not in text and " onclick=" not in text
