"""The control server's listen addresses: several at once, one missing address never stops the rest, and retry."""
import json
import threading
import time
import urllib.error
import urllib.request

import pytest

import server


def test_parse_bind():
    assert server.parse_bind(None) == ["0.0.0.0"] and server.parse_bind("") == ["0.0.0.0"] and server.parse_bind(" , ,") == ["0.0.0.0"]
    assert server.parse_bind("127.0.0.1, 192.168.0.63,127.0.0.1 ,100.1.2.3") == ["127.0.0.1", "192.168.0.63", "100.1.2.3"]


def get(port, host):
    req = urllib.request.Request(f"http://{host}:{port}/approve/none?sig=x", method="POST", data=b"")
    try:
        urllib.request.urlopen(req, timeout=5)
    except urllib.error.HTTPError as e:
        return e.code
    return 200


def test_two_real_listeners_answer_and_a_third_wrong_address_does_not_stop_them(monkeypatch):
    monkeypatch.setattr(server, "load_maintenance", lambda: None)
    servers = server.start_server("127.0.0.1,127.0.0.2,192.0.2.99", port=0, retry_s=3600)
    try:
        assert len(servers) == 2                                                  # 192.0.2.99 is not ours: skipped, not fatal
        for srv in servers:
            host, port = srv.server_address
            assert get(port, host) in (404, 503)                                  # the real handler answered
    finally:
        for srv in servers:
            srv.shutdown()
            srv.server_close()


def test_a_missing_address_is_retried_until_it_exists(monkeypatch):
    monkeypatch.setattr(server, "load_maintenance", lambda: None)
    state = {"tailnet_up": False, "calls": []}

    def fake_bind(host, port):
        state["calls"].append(host)
        if host == "100.9.9.9" and not state["tailnet_up"]:
            raise OSError(99, "Cannot assign requested address")
        return f"server-{host}"
    servers = server.start_server("192.168.0.63,100.9.9.9", port=9001, bind_fn=fake_bind, retry_s=0.05)
    assert servers == ["server-192.168.0.63"]
    time.sleep(0.2)
    assert servers == ["server-192.168.0.63"] and state["calls"].count("100.9.9.9") >= 2      # still trying, LAN untouched
    state["tailnet_up"] = True
    for _ in range(40):
        if len(servers) == 2:
            break
        time.sleep(0.05)
    assert servers == ["server-192.168.0.63", "server-100.9.9.9"]
    n = state["calls"].count("100.9.9.9")
    time.sleep(0.2)
    assert state["calls"].count("100.9.9.9") == n and state["calls"].count("192.168.0.63") == 1   # it stops retrying once bound


def test_the_default_is_unchanged_every_address(monkeypatch):
    monkeypatch.setattr(server, "load_maintenance", lambda: None)
    calls = []
    server.start_server(None, port=9001, bind_fn=lambda h, p: calls.append((h, p)) or "s")
    assert calls == [("0.0.0.0", 9001)] or calls == [(server.CONTROL_BIND_HOST, 9001)]
