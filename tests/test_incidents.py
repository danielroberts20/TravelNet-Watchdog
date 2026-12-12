"""Incident history: open/close rules, maintenance, restart carry-over, bounded storage, and never raising."""
import json

from incidents import IncidentLog

T0 = 1_800_000_000.0


def make(tmp_path, **kw):
    return IncidentLog(str(tmp_path / "incidents.jsonl"), str(tmp_path / "incident_open.json"), **kw)


OK = dict(internet=True, lan=True, api=True, ssh=True)
API_DOWN = dict(internet=True, lan=True, api=False, ssh=True)


def feed(log, start, n, healthy, signals, step=60, mono0=1000.0, **kw):
    for i in range(n):
        t = start + i * step
        log.observe(t, healthy, False, signals, mono=mono0 + (t - T0), **kw)


def test_healthy_cycles_record_nothing(tmp_path):
    inc = make(tmp_path)
    feed(inc, T0, 20, True, OK)
    assert inc.open is None and inc.recent() == []


def test_an_outage_is_recorded_with_signals_actions_and_duration(tmp_path):
    inc = make(tmp_path)
    feed(inc, T0, 4, False, API_DOWN, failures=3)
    inc.observe(T0 + 300, False, False, API_DOWN, action="restart_api", failures=5, mono=1300.0)
    inc.observe(T0 + 360, False, False, dict(API_DOWN, ssh=False), failures=6, mono=1360.0)
    assert inc.open["signals"] == ["api", "ssh"] and inc.open["max_failures"] == 6
    feed(inc, T0 + 420, 2, True, OK)
    assert inc.open is None
    [rec] = inc.recent()
    assert rec["signals"] == ["api", "ssh"] and rec["actions"] == [{"at": T0 + 300, "action": "restart_api"}]
    assert rec["start"] == T0 and rec["end"] == T0 + 420 and rec["duration_s"] == 420
    assert rec["max_failures"] == 6 and rec["clock_suspect"] is False and "restarted" not in rec


def test_one_healthy_cycle_does_not_close_it_and_a_relapse_continues_the_same_incident(tmp_path):
    inc = make(tmp_path)
    feed(inc, T0, 2, False, API_DOWN)
    feed(inc, T0 + 120, 1, True, OK)
    feed(inc, T0 + 180, 1, False, API_DOWN)
    feed(inc, T0 + 240, 2, True, OK)
    assert len(inc.recent()) == 1


def test_maintenance_neither_opens_nor_closes(tmp_path):
    inc = make(tmp_path)
    for i in range(10):
        inc.observe(T0 + i * 60, False, True, API_DOWN)         # planned reboot: unhealthy but in maintenance
    assert inc.open is None and inc.recent() == []
    feed(inc, T0 + 700, 2, False, API_DOWN)
    for i in range(10):
        inc.observe(T0 + 900 + i * 60, True, True, OK)           # healthy cycles in maintenance do not close it
    assert inc.open is not None


def test_host_flags_and_manual_actions_are_noted_once(tmp_path):
    inc = make(tmp_path)
    manual = {"name": "Power cycle", "started_at": T0 + 100}
    for i in range(3):
        inc.observe(T0 + i * 60, False, False, API_DOWN, host={"storage_trouble": True}, manual=manual)
    assert inc.open["host"] == ["storage_trouble"]
    assert inc.open["actions"] == [{"at": T0 + 100, "action": "manual: Power cycle"}]


def test_an_old_manual_action_from_before_the_outage_is_not_attributed_to_it(tmp_path):
    inc = make(tmp_path)
    old = {"name": "Reboot", "started_at": T0 - 5000}
    inc.observe(T0 - 100, True, False, OK, manual=old)           # seen while healthy
    inc.observe(T0, False, False, API_DOWN, manual=old)
    assert inc.open["actions"] == []


def test_restart_mid_outage_continues_and_marks_it_restarted(tmp_path):
    inc = make(tmp_path)
    feed(inc, T0, 3, False, API_DOWN, failures=2)
    inc2 = make(tmp_path)
    inc2.load()
    assert inc2.open["start"] == T0 and inc2.open["restarted"] is True
    feed(inc2, T0 + 600, 2, True, OK, mono0=5.0)
    [rec] = inc2.recent()
    assert rec["restarted"] is True and rec["duration_s"] == 600
    assert not (tmp_path / "incident_open.json").exists()


def test_wall_clock_jump_during_an_incident_is_flagged_and_duration_uses_the_monotonic_clock(tmp_path):
    inc = make(tmp_path)
    inc.observe(T0, False, False, API_DOWN, mono=100.0)
    inc.observe(T0 + 60 + 15_000_000, False, False, API_DOWN, mono=160.0)    # NTP stepped the clock forward
    inc.observe(T0 + 120 + 15_000_000, True, False, OK, mono=220.0)
    inc.observe(T0 + 180 + 15_000_000, True, False, OK, mono=280.0)
    [rec] = inc.recent()
    assert rec["duration_s"] == 120 and rec["clock_suspect"] is True


def test_implausible_duration_is_dropped_not_reported(tmp_path):
    inc = make(tmp_path)
    inc.observe(T0, False, False, API_DOWN)                       # no monotonic clock: wall time only
    inc.observe(T0 + 60 * 24 * 3600, True, False, OK)
    inc.observe(T0 + 60 * 24 * 3600 + 60, True, False, OK)
    assert inc.recent()[0]["duration_s"] is None


def test_history_is_bounded_and_newest_first(tmp_path):
    inc = make(tmp_path, max_records=5)
    for n in range(8):
        base = T0 + n * 10_000
        feed(inc, base, 1, False, API_DOWN)
        feed(inc, base + 60, 2, True, OK)
    recs = inc.recent(50)
    assert len(recs) == 5 and recs[0]["start"] == T0 + 7 * 10_000 and recs[-1]["start"] == T0 + 3 * 10_000


def test_corrupt_files_are_tolerated(tmp_path):
    (tmp_path / "incidents.jsonl").write_text('{"start": 1}\nnot json\n\n')
    (tmp_path / "incident_open.json").write_text("not json")
    inc = make(tmp_path)
    inc.load()
    assert inc.open is None and inc.recent() == [{"start": 1}]


def test_unwritable_location_never_raises(tmp_path):
    inc = IncidentLog(str(tmp_path / "missing" / "i.jsonl"), str(tmp_path / "missing" / "o.json"))
    feed(inc, T0, 2, False, API_DOWN)
    feed(inc, T0 + 120, 2, True, OK)
    assert inc.open is None and inc.recent() == []


def test_bad_input_does_not_raise(tmp_path):
    inc = make(tmp_path)
    inc.observe(T0, False, False, None)                           # signals missing entirely
    assert inc.open is not None and inc.open["signals"] == []


def test_status_shape(tmp_path):
    inc = make(tmp_path)
    feed(inc, T0, 1, False, API_DOWN)
    s = inc.status()
    assert s["open"]["signals"] == ["api"] and s["recent"] == []
    json.dumps(s)
