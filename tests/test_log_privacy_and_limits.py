"""Mirrored logs are redacted, log routes read only file tails, and the server bounds requests and risky actions."""
import json
import socket
import threading
import urllib.error
import urllib.request
from unittest.mock import patch

import pytest

import logtools
import server

TOKEN = "tok-123"


# --- redaction ---

@pytest.mark.parametrize("raw,gone", [
    ("location detected at -37.85387, 145.02007 (acc 5)", ["-37.85387", "145.02007"]),
    ("lat=-37.85387 lon=145.02007", ["37.85387", "145.02007"]),
    ("latitude: 51.50735, longitude: -0.12776", ["51.50735", "0.12776"]),
    ("stored /private/var/mobile/Media/DCIM/100APPLE/IMG_1234.HEIC ok", ["IMG_1234", "DCIM"]),
    ("photo upload.JPG and clip.mov and x.png", ["upload", "clip", "x.png"]),
])
def test_sensitive_values_are_removed(raw, gone):
    out = logtools.redact(raw)
    for g in gone:
        assert g not in out


def test_ordinary_log_text_survives():
    line = "2026-12-01 13:42:01 | INFO | main | Database initialized. rate 1.5, 2.25 balance 12.50 GBP"
    assert logtools.redact(line) == line


def test_redaction_marks_what_was_removed():
    out = logtools.redact("at -37.85387, 145.02007 saved IMG_1.HEIC")
    assert "<coords>" in out and "<photo>" in out


def test_mirror_writes_only_redacted_text(tmp_path):
    import log_mirror
    result = type("R", (), {"returncode": 0, "stdout": "pos -37.85387, 145.02007 IMG_9.HEIC\n", "stderr": ""})()
    with patch.object(log_mirror.subprocess, "run", return_value=result), \
         patch.object(log_mirror, "MIRROR_CONTAINERS", ["travelnet"]):
        logs = []
        fake = type("L", (), {"info": lambda self, m: logs.append(m), "warning": lambda self, m: logs.append(m)})()
        with patch.dict(log_mirror._loggers, {"travelnet": fake}):
            log_mirror.mirror_travelnet_logs()
    text = "\n".join(logs)
    assert "37.85387" not in text and "IMG_9" not in text and "<coords>" in text


# --- tail reading ---

def test_tail_lines_matches_a_full_read(tmp_path):
    p = tmp_path / "big.log"
    p.write_text("".join(f"line {i}\n" for i in range(50_000)))
    assert logtools.tail_lines(str(p), 5) == [f"line {i}" for i in range(49_995, 50_000)]


def test_tail_lines_on_small_and_edge_files(tmp_path):
    p = tmp_path / "s.log"
    p.write_text("one\ntwo\n")
    assert logtools.tail_lines(str(p), 100) == ["one", "two"]
    p.write_text("")
    assert logtools.tail_lines(str(p), 3) == []


def test_tail_lines_never_reads_the_whole_file(tmp_path):
    p = tmp_path / "huge.log"
    p.write_text("x" * 100 + "\n" )
    with open(p, "ab") as f:
        for _ in range(2000):
            f.write(b"y" * 1000 + b"\n")
    reads = []
    real_open = open

    class Spy:
        def __init__(self, f): self.f = f
        def __enter__(self): return self
        def __exit__(self, *a): self.f.close()
        def seek(self, *a, **k): return self.f.seek(*a, **k)
        def read(self, n=-1): reads.append(n); return self.f.read(n)

    with patch("logtools.open", lambda *a, **k: Spy(real_open(*a, **k)), create=True):
        out = logtools.tail_lines(str(p), 2)
    assert len(out) == 2 and sum(r for r in reads if r > 0) < 600_000 and -1 not in reads


def test_tail_bytes_caps_and_flags(tmp_path):
    p = tmp_path / "m.log"
    p.write_bytes(b"a" * 5000)
    data, truncated = logtools.tail_bytes(str(p), 1000)
    assert len(data) == 1000 and truncated is True
    data, truncated = logtools.tail_bytes(str(p), 10_000)
    assert len(data) == 5000 and truncated is False


# --- server: routes, cooldown, concurrency ---

@pytest.fixture
def base(tmp_path):
    log = tmp_path / "watchdog.log"
    log.write_text("one\ntwo\nthree\n")
    mirror = tmp_path / "mirror"
    mirror.mkdir()
    (mirror / "travelnet.log").write_bytes(b"m" * 3000)
    httpd = server.BoundedThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    with patch.object(server, "WATCHDOG_ADMIN_TOKEN", TOKEN), patch.object(server, "_LOG_PATH", str(log)), \
         patch.object(server, "MIRROR_LOG_DIR", str(mirror)), patch.object(server, "_run_action") as run_action, \
         patch.dict(server._last_started, clear=True):
        yield f"http://127.0.0.1:{httpd.server_port}", httpd, run_action
    httpd.shutdown()


def call(url, method="GET"):
    req = urllib.request.Request(url, method=method, data=b"" if method == "POST" else None)
    req.add_header("Authorization", f"Bearer {TOKEN}")
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, r.read(), dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read(), dict(e.headers)


def test_log_routes_return_the_right_tail(base):
    url, _, _ = base
    assert json.loads(call(url + "/logs?n=2")[1])["lines"] == ["two", "three"]
    assert json.loads(call(url + "/logs/watchdog?lines=1")[1])["lines"] == ["three"]


def test_mirror_route_is_size_capped_and_flagged(base):
    url, _, _ = base
    with patch.object(server, "MIRROR_RESPONSE_MAX_BYTES", 1000):
        status, body, headers = call(url + "/logs/travelnet")
    assert status == 200 and len(body) == 1000 and headers.get("X-Truncated") == "1"


def test_power_cycle_has_a_cooldown_but_other_actions_do_not(base):
    url, _, run_action = base
    assert call(url + "/action/power-cycle?confirm=yes", "POST")[0] == 200
    status, body, _ = call(url + "/action/power-cycle?confirm=yes", "POST")
    assert status == 429 and json.loads(body)["retry_after_seconds"] > 0
    assert call(url + "/action/restart-docker?confirm=yes", "POST")[0] == 200
    assert call(url + "/action/restart-docker?confirm=yes", "POST")[0] == 200
    assert run_action.call_count == 3


def test_cooldown_expires(base):
    url, _, _ = base
    assert call(url + "/action/power-cycle?confirm=yes", "POST")[0] == 200
    server._last_started["power-cycle"] -= server.ACTION_COOLDOWN_S["power-cycle"] + 1
    assert call(url + "/action/power-cycle?confirm=yes", "POST")[0] == 200


def test_extra_connections_get_503_not_a_new_thread():
    httpd = server.BoundedThreadingHTTPServer(("127.0.0.1", 0), server.Handler, max_concurrent=1)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        port = httpd.server_port
        hog = socket.create_connection(("127.0.0.1", port))        # occupies the only slot (sends nothing)
        for _ in range(50):
            if not httpd._slots.acquire(blocking=False):
                break
            httpd._slots.release()
            threading.Event().wait(0.05)
        second = socket.create_connection(("127.0.0.1", port))
        second.settimeout(3)
        assert second.recv(100).startswith(b"HTTP/1.1 503")
        second.close(); hog.close()
    finally:
        httpd.shutdown()
