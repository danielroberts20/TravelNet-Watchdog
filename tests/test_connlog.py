"""Connectivity log: writes only on change, hourly line, trimming, classification and that it never raises."""
import json
import subprocess

import connlog
from connlog import ConnLog, classify, default_gateway, ping_ok


def rows(p):
    return [json.loads(x) for x in p.read_text().splitlines()]


def test_writes_start_then_only_changes(tmp_path):
    p = tmp_path / "c.jsonl"
    c = ConnLog(str(p))
    for i in range(10):
        c.observe(1000 + i * 60, i * 60.0, True, True)
    assert [r.get("event") for r in rows(p)] == ["_start", "change"]
    c.observe(1700, 700.0, True, False)
    c.observe(1760, 760.0, True, False)
    c.observe(1820, 820.0, True, True)
    r = rows(p)
    assert [x["why"] for x in r[2:]] == ["upstream down (router answers, internet does not)", "ok"]


def test_hourly_line_while_steady(tmp_path):
    p = tmp_path / "c.jsonl"
    c = ConnLog(str(p))
    c.observe(0, 0.0, True, True)
    c.observe(3000, 3000.0, True, True)
    c.observe(3700, 3700.0, True, True)
    assert [x.get("event") for x in rows(p)] == ["_start", "change", "hourly"]


def test_router_down_is_told_apart_from_upstream_down():
    assert "upstream" in classify(True, False)
    assert classify(False, False) == "router not answering"
    assert classify(True, True) == "ok"


def test_trims_to_max_lines(tmp_path):
    p = tmp_path / "c.jsonl"
    c = ConnLog(str(p), max_lines=5)
    for i in range(20):
        c.observe(i, float(i), i % 2 == 0, True)
    assert len(rows(p)) == 5


def test_never_raises_on_bad_path_or_input(tmp_path):
    ConnLog(str(tmp_path / "no" / "dir" / "c.jsonl")).observe(1, 1.0, True, True)
    ConnLog(str(tmp_path / "c.jsonl")).observe("x", None, None, None)


def test_ping_and_gateway_helpers_use_injected_runner():
    fake = lambda rc, out="": (lambda *a, **k: subprocess.CompletedProcess(a, rc, stdout=out))
    assert ping_ok("h", fake(0)) and not ping_ok("h", fake(1)) and not ping_ok(None, fake(0))
    assert default_gateway(fake(0, "default via 10.0.0.1 dev eth0 proto dhcp")) == "10.0.0.1"
    assert default_gateway(fake(0, "")) is None
