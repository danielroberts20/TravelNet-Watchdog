"""Check history: only changes are stored, it survives a restart, trimming is clock-safe, and it never raises."""
import json

from history import History


def mk(tmp_path, **kw):
    return History(str(tmp_path / "history.jsonl"), **kw)


def test_only_changes_are_recorded(tmp_path):
    h = mk(tmp_path)
    h.observe(100, {"api": True, "lan": True})
    h.observe(160, {"api": True, "lan": True})
    h.observe(220, {"api": False, "lan": True})
    h.observe(280, {"api": False, "lan": True})
    h.observe(340, {"api": True, "lan": True})
    api = [(e["t"], e["ok"]) for e in h.view(400, 1)["events"] if e["s"] == "api"]
    assert api == [(100, True), (220, False), (340, True)]
    lines = (tmp_path / "history.jsonl").read_text().splitlines()
    assert len(lines) == 4                       # api x3, lan x1


def test_unknown_values_are_ignored(tmp_path):
    h = mk(tmp_path)
    h.observe(100, {"api": None, "lan": "yes"})
    assert [e for e in h.view(200, 1)["events"] if e["s"] in ("api", "lan")] == []


def test_restart_restores_state_and_marks_a_start(tmp_path):
    h = mk(tmp_path)
    h.observe(100, {"api": False})
    h2 = mk(tmp_path)
    h2.load(500)
    h2.observe(560, {"api": False})              # same as before the restart: no new event
    h2.observe(620, {"api": True})
    ev = h2.view(700, 1)["events"]
    assert [(e["s"], e.get("ok")) for e in ev] == [("api", False), ("_start", None), ("api", True)]


def test_view_carries_in_the_state_at_the_window_start(tmp_path):
    h = mk(tmp_path)
    h.observe(0, {"api": False})
    h.observe(10_000, {"api": True})
    ev = h.view(10_000 + 3600, 1)["events"]
    assert [(e["t"], e["ok"]) for e in ev] == [(0, False), (10_000, True)]      # the old failure is carried in
    ev = h.view(10_000 + 3 * 3600, 1)["events"]
    assert ev == [{"t": 10_000, "s": "api", "ok": True}]        # the carried-in event, nothing newer


def test_old_events_are_trimmed_only_while_the_clock_is_sane(tmp_path):
    p = tmp_path / "history.jsonl"
    p.write_text(json.dumps({"t": 10, "s": "api", "ok": False}) + "\n" + json.dumps({"t": 1_000_000, "s": "api", "ok": True}) + "\n")
    h = History(str(p), retention_s=3600)
    h.load(2_000_000)
    assert [e["t"] for e in h._events if e["s"] == "api"] == []          # both older than retention
    p.write_text(json.dumps({"t": 5_000_000, "s": "api", "ok": True}) + "\n")
    h = History(str(p), retention_s=3600)
    h.load(1_000)                                                       # clock far behind the record: keep it all
    assert any(e["t"] == 5_000_000 for e in h._events)


def test_series_is_sampled_and_bounded(tmp_path):
    h = mk(tmp_path, series_len=3, sample_s=60)
    for i in range(10):
        h.observe(i * 61, {}, {"metrics": {"cpus": 4, "load1": 2.0, "mem_pct": 50.0}})
    s = h.view(10 * 61, 24)["series"]
    assert len(s["t"]) == 3 and s["load_pct"][0] == 50.0 and s["mem_pct"][0] == 50.0


def test_bad_input_and_unwritable_path_never_raise(tmp_path):
    h = History("/nonexistent-dir/x.jsonl")
    h.observe(1, {"api": False}, {"metrics": "nonsense"})
    h.observe(2, None)
    h.load(3)
    assert h.view(10, 1)["events"]
