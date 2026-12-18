"""Host observer: alert manager, flapping, self-health, readiness evaluation, maintenance persistence."""
import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import host_monitor as hm
import recovery_state
import selfcheck
from alerting import AlertManager, Issue
from flap import FlapDetector
from observer import Observer

NOW = 1_800_000_000.0


def iso(ts):
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(timespec="seconds")


# ---------------- AlertManager ----------------

def make_manager(remind=100):
    sent, fails, clears = [], [], []
    m = AlertManager(lambda t, b: sent.append((t, b)), fails.append, lambda: clears.append(1), remind)
    return m, sent, fails, clears


def test_new_issue_notifies_once_and_not_again():
    m, sent, _, _ = make_manager()
    issue = Issue("k", "warn", "Title", "text")
    m.update([issue], NOW)
    m.update([issue], NOW + 10)
    assert len(sent) == 1 and "Title: text" in sent[0][1]


def test_reminder_after_interval_with_duration():
    m, sent, _, _ = make_manager(remind=100)
    issue = Issue("k", "warn", "Title", "text")
    m.update([issue], NOW)
    m.update([issue], NOW + 99)
    m.update([issue], NOW + 150)
    assert len(sent) == 2 and sent[1][1].startswith("Still open (2 min)")


def test_per_issue_remind_overrides_default():
    m, sent, _, _ = make_manager(remind=1000)
    issue = Issue("k", "warn", "T", "x", remind_s=10)
    m.update([issue], NOW)
    m.update([issue], NOW + 11)
    assert len(sent) == 2


def test_resolved_notice_and_silent_resolution():
    m, sent, _, _ = make_manager()
    m.update([Issue("a", "warn", "A", "x"), Issue("b", "warn", "B", "x", announce_resolved=False)], NOW)
    sent.clear()
    m.update([], NOW + 3600)
    assert len(sent) == 1 and "Resolved: A" in sent[0][1] and "1 h" in sent[0][1]


def test_critical_goes_to_email_and_clears_when_resolved():
    m, sent, fails, clears = make_manager()
    m.update([Issue("c", "critical", "Disk", "full")], NOW)
    assert fails == ["Disk: full"] and m.email_down
    m.update([Issue("c", "critical", "Disk", "full")], NOW + 1)
    assert len(fails) == 1
    m.update([], NOW + 2)
    assert clears == [1] and not m.email_down


def test_warn_never_emails():
    m, _, fails, clears = make_manager()
    m.update([Issue("w", "warn", "W", "x")], NOW)
    m.update([], NOW + 1)
    assert fails == [] and clears == []


def test_state_roundtrip_prevents_reannouncing_and_clamps_future_times():
    m, sent, _, _ = make_manager()
    issue = Issue("k", "critical", "T", "x")
    m.update([issue], NOW)
    saved = json.loads(json.dumps(m.state()))
    m2, sent2, fails2, _ = make_manager()
    m2.load(saved, NOW - 1000)          # clock went backwards: times clamp to "now"
    assert m2.open["k"]["first"] == NOW - 1000 and m2.email_down
    m2.update([issue], NOW - 999)
    assert sent2 == [] and fails2 == []


def test_load_ignores_garbage():
    m, *_ = make_manager()
    m.load({"open": {"k": "nope"}, "email_down": "x"}, NOW)
    assert m.open == {}


# ---------------- FlapDetector ----------------

def test_flapping_detected_and_expires():
    f = FlapDetector(1800, 4)
    for i, ok in enumerate([True, False, True, False, True]):
        f.observe(ok, NOW + i * 60)
    assert f.is_flapping() and f.transitions == 4
    f.observe(True, NOW + 4000)
    assert not f.is_flapping()


def test_steady_states_do_not_flap():
    f = FlapDetector(1800, 4)
    for i in range(20):
        f.observe(False, NOW + i * 60)
    assert not f.is_flapping()


# ---------------- selfcheck ----------------

def test_decode_throttled_bits():
    t = selfcheck.decode_throttled(0x50005)
    assert t["undervoltage_now"] and t["throttled_now"] and t["undervoltage_occurred"] and t["throttled_occurred"]
    assert not any(selfcheck.decode_throttled(0).values())


def test_self_power_is_one_quiet_issue_whatever_the_flags():
    (now_issue,) = selfcheck.evaluate_self(0x5, None)
    (hist,) = selfcheck.evaluate_self(0x50000, None)
    for i in (now_issue, hist):
        assert i.key == "self_power" and i.remind_s == 86400 and i.announce_resolved is False
    assert "right now" in now_issue.text and "since boot" in hist.text
    assert selfcheck.evaluate_self(0, (10**10, 10**11)) == []
    assert selfcheck.evaluate_self(None, None) == []


def test_flickering_power_flags_send_one_push_not_a_stream():
    flags = iter([0x50005, 0x50000, 0x50005, 0x50000, 0x50005, 0x50001, 0x50000, 0x50004, 0x50000, 0x50005])
    sent = []
    obs = Observer(lambda t, b: sent.append((t, b)), fetch_api=lambda: None, fetch_gate=lambda now: None,
                   read_throttled=lambda: next(flags), read_disk=lambda: (10**10, 10**11),
                   email_fail_fn=lambda b: None, email_clear_fn=lambda: None,
                   poll_cycles=1000, confirm_polls=2, self_cycles=1)
    for i in range(10):
        obs.cycle(i, NOW + i * 300, True, True, True, False)
    assert len(sent) == 1 and "Watchdog Pi power" in sent[0][1]
    assert not any("Resolved" in b for _, b in sent)


def test_power_flag_clearing_after_a_reboot_is_silent():
    sent = []
    obs = Observer(lambda t, b: sent.append((t, b)), fetch_api=lambda: None, fetch_gate=lambda now: None,
                   read_throttled=lambda: 0x50000, read_disk=lambda: (10**10, 10**11),
                   email_fail_fn=lambda b: None, email_clear_fn=lambda: None,
                   poll_cycles=1000, confirm_polls=2, self_cycles=1)
    obs.cycle(1, NOW, True, True, True, False)
    obs._read_throttled = lambda: 0
    obs.cycle(2, NOW + 300, True, True, True, False)
    assert len(sent) == 1                                   # the alert only; no "resolved" push


def test_self_disk_low_by_bytes_and_fraction():
    assert selfcheck.evaluate_self(0, (100 * 1024 * 1024, 10**12))[0].key == "self_disk"
    assert selfcheck.evaluate_self(0, (5 * 10**9, 10**11))[0].key == "self_disk"


def test_read_throttled_parses_and_tolerates_missing_tool():
    run = lambda *a, **k: SimpleNamespace(stdout="throttled=0x50005\n")
    assert selfcheck.read_throttled(run) == 0x50005
    assert selfcheck.read_throttled(MagicMock(side_effect=FileNotFoundError)) is None


def test_clock_skew():
    assert selfcheck.clock_skew_issue(500)[0].key == "self_clock"
    assert selfcheck.clock_skew_issue(-500)[0].key == "self_clock"
    assert selfcheck.clock_skew_issue(5) == [] and selfcheck.clock_skew_issue(None) == []


# ---------------- host_monitor ----------------

CLOCK = {"now": NOW}       # the fake "TravelNet Pi" clock follows the cycle time, so skew stays at 0


def readiness(**over):
    base = {"ready": True, "reasons": [], "db_write": {"ok": True}, "hdd_mounted": {"ok": True},
            "disk": {"ok": True, "free_mb": 9000},
            "host_report": {"state": "ok", "age_seconds": 60, "report": {"status": "ok", "alerts": [], "metrics": {}}},
            "generated_at": iso(CLOCK["now"])}
    base.update(over)
    return base


def test_evaluate_healthy_is_empty():
    assert hm.evaluate(readiness()) == []


def test_evaluate_each_failure():
    keys = {i.key: i for i in hm.evaluate(readiness(
        db_write={"ok": False, "error": "locked"}, hdd_mounted={"ok": False}, disk={"ok": False, "free_mb": 100}))}
    assert set(keys) == {"db_write", "hdd", "disk_low"} and all(i.severity == "critical" for i in keys.values())
    assert "locked" in keys["db_write"].text and "100 MB" in keys["disk_low"].text


def test_evaluate_host_report_states():
    for state in ("missing", "stale", "unreadable"):
        (i,) = hm.evaluate(readiness(host_report={"state": state, "age_seconds": 3600}))
        assert i.key == "host_report" and i.severity == "warn"
    rep = {"status": "critical", "alerts": [{"title": "SMART", "critical": True}, {"title": "RAM", "critical": False}]}
    (i,) = hm.evaluate(readiness(host_report={"state": "critical", "report": rep}))
    assert i.key == "host_critical" and "SMART" in i.text and "RAM" not in i.text


def test_evaluate_overloaded_mentions_waiting():
    rep = {"status": "ok", "overloaded": True, "metrics": {"load5": 26.5, "cpus": 4, "swap_pct": 100}}
    (i,) = hm.evaluate(readiness(host_report={"state": "ok", "report": rep}))
    assert i.key == "overloaded" and "26.5" in i.text and "wait" in i.text


def test_evaluate_gate_payload_without_api_fields_is_not_flagged():
    assert hm.evaluate({"ready": None, "host_report": {"state": "ok", "report": {"status": "ok"}}}) == []


def test_summary_exposes_veto_inputs():
    rep = {"status": "critical", "storage_trouble": True, "overloaded": True, "metrics": {"load5": 9}}
    s = hm.summary(readiness(host_report={"state": "critical", "report": rep}), NOW, "api")
    assert s["known"] and s["storage_trouble"] and s["overloaded"] and s["source"] == "api"
    assert hm.summary(None, NOW, "gate") == {"known": False, "polled_at": NOW, "source": "gate"}


def test_report_state_staleness():
    rep = {"generated_at": iso(NOW - 60), "status": "ok"}
    assert hm.report_state(rep, NOW)["state"] == "ok"
    assert hm.report_state({"generated_at": iso(NOW - 4000), "status": "ok"}, NOW)["state"] == "stale"
    assert hm.report_state({}, NOW)["state"] == "unreadable"


def test_fetch_via_gate_parses_report_before_container_list():
    out = json.dumps({"generated_at": iso(NOW - 30), "status": "warn", "alerts": []}, indent=1)
    run = lambda *a, **k: SimpleNamespace(returncode=0, stdout=out + "\ntravelnet Up 1h (healthy)\n")
    r = hm.fetch_via_gate(NOW, run)
    assert r["source"] == "gate" and r["host_report"]["state"] == "warn"
    args = None
    def run2(cmd, **k):
        nonlocal args
        args = cmd
        return SimpleNamespace(returncode=0, stdout=out)
    hm.fetch_via_gate(NOW, run2)
    assert args[-1] == "status" and "BatchMode=yes" in args


def test_fetch_via_gate_failures_return_none():
    assert hm.fetch_via_gate(NOW, lambda *a, **k: SimpleNamespace(returncode=255, stdout="")) is None
    assert hm.fetch_via_gate(NOW, lambda *a, **k: SimpleNamespace(returncode=0, stdout="refused")) is None
    assert hm.fetch_via_gate(NOW, MagicMock(side_effect=OSError)) is None


def test_fetch_via_api_ok_and_failures():
    resp = MagicMock(); resp.json.return_value = {"ready": True}
    assert hm.fetch_via_api(lambda *a, **k: resp) == {"ready": True}
    assert hm.fetch_via_api(MagicMock(side_effect=OSError)) is None
    resp.json.return_value = ["x"]
    assert hm.fetch_via_api(lambda *a, **k: resp) is None


# ---------------- Observer ----------------

def make_observer(api=None, gate=None, throttled=0, disk=(10**10, 10**11), confirm=2):
    sent = []
    obs = Observer(lambda t, b: sent.append((t, b)),
                   fetch_api=lambda: api() if callable(api) else api,
                   fetch_gate=lambda now: gate, read_throttled=lambda: throttled, read_disk=lambda: disk,
                   email_fail_fn=lambda b: None, email_clear_fn=lambda: None,
                   poll_cycles=1, confirm_polls=confirm, self_cycles=1)
    return obs, sent


def tick(obs, i, at, healthy=True, maintenance=False, api_ok=True):
    CLOCK["now"] = at
    obs.cycle(i, at, True, api_ok, healthy, maintenance)


def run(obs, n, start=0, healthy=True, maintenance=False, api_ok=True):
    for i in range(start, start + n):
        tick(obs, i, NOW + i * 60, healthy, maintenance, api_ok)


def test_bad_poll_needs_confirmation_then_alerts_then_resolves():
    bad = readiness(db_write={"ok": False, "error": "locked"})
    state = {"r": bad}
    obs, sent = make_observer(api=lambda: state["r"])
    run(obs, 1)
    assert sent == []                       # one bad poll is not enough (deploy blip)
    run(obs, 1, start=1)
    assert len(sent) == 1 and "Database" in sent[0][1]
    state["r"] = readiness()
    run(obs, 1, start=2)
    assert "Resolved: Database" in sent[-1][1]


def test_transient_blip_never_alerts():
    seq = iter([readiness(db_write={"ok": False}), readiness(), readiness(db_write={"ok": False}), readiness()])
    obs, sent = make_observer(api=lambda: next(seq))
    run(obs, 4)
    assert sent == []


def test_api_down_falls_back_to_gate_and_unknown_host_raises_nothing():
    gate = {"ready": None, "host_report": {"state": "critical", "report": {"alerts": [{"title": "SMART", "critical": True}]}}}
    obs, sent = make_observer(api=None, gate=gate)
    run(obs, 2, api_ok=False)
    assert any("SMART" in b for _, b in sent) and obs.host["source"] == "gate"
    obs2, sent2 = make_observer(api=None, gate=None)
    run(obs2, 3, api_ok=False)
    assert sent2 == [] and obs2.host["known"] is False


def test_maintenance_pauses_everything():
    obs, sent = make_observer(api=readiness(db_write={"ok": False}), throttled=0x5)
    run(obs, 5, maintenance=True)
    assert sent == []
    run(obs, 2, start=5)
    assert sent                              # resumes afterwards


def test_flapping_alert_raised():
    obs, sent = make_observer(api=readiness())
    for i, ok in enumerate([True, False, True, False, True, False]):
        tick(obs, i, NOW + i * 60, healthy=ok, api_ok=ok)
    assert any("flapping" in b.lower() for _, b in sent)


def test_self_health_alert_immediate_and_gets_daily_reminder():
    obs, sent = make_observer(api=lambda: readiness(), throttled=0x5)
    run(obs, 1)
    assert len(sent) == 1 and "power" in sent[0][1].lower()
    tick(obs, 10, NOW + 3600)
    assert len(sent) == 1                    # not reminded after an hour
    tick(obs, 11, NOW + 90000)
    assert len(sent) == 2


def test_observer_state_roundtrip_through_recovery_state():
    obs, sent = make_observer(api=lambda: readiness(db_write={"ok": False}))
    run(obs, 2)
    saved = json.loads(json.dumps({"saved_at": NOW, "observer": obs.state()}))
    restored = recovery_state.restore(saved, NOW + 99999, 900)   # very stale: observer still kept
    obs2, sent2 = make_observer(api=lambda: readiness(db_write={"ok": False}))
    obs2.load(restored["observer"], NOW + 99999)
    for i in range(3):
        tick(obs2, 1000 + i, NOW + 99999 + i * 60)
    # Already announced: after a "reboot" only a due reminder may go out, never a new alert or a resolution.
    assert all(b.startswith("Still open") for _, b in sent2) and len(sent2) == 1
    assert recovery_state.restore({}, NOW, 900)["observer"] == {}


# ---------------- maintenance persistence ----------------

def test_maintenance_survives_restart_and_clamps(tmp_path, monkeypatch):
    import server
    path = str(tmp_path / "m.json")
    monkeypatch.setattr(server, "MAINTENANCE_PATH", path)
    monkeypatch.setattr(server, "_push_maintenance_to_pico", lambda a: None)
    server.set_maintenance_mode(forced=True)
    assert json.load(open(path))["forced"] is True
    until = server._maintenance_until
    server._maintenance_until, server._maintenance_forced = 0.0, False       # simulate restart
    server.load_maintenance(now=until - 100)
    assert server.is_maintenance_forced() or server._maintenance_forced
    server.clear_maintenance_mode()
    assert json.load(open(path))["until"] == 0.0
    server.load_maintenance()
    assert not server.is_maintenance_mode()
    # a wildly future end time (clock was wrong) is clamped to the normal window
    recovery_state.save_state(path, {"until": 9e12, "forced": False})
    server.load_maintenance(now=1000.0)
    assert server._maintenance_until == 1000.0 + server.MAINTENANCE_MAX_SECONDS
    server._maintenance_until, server._maintenance_forced = 0.0, False


def test_maintenance_expired_or_garbage_is_ignored(tmp_path, monkeypatch):
    import server
    path = tmp_path / "m.json"
    monkeypatch.setattr(server, "MAINTENANCE_PATH", str(path))
    server._maintenance_until = 0.0
    path.write_text("garbage{")
    server.load_maintenance(now=1000.0)
    assert server._maintenance_until == 0.0
    recovery_state.save_state(str(path), {"until": 500.0, "forced": True})
    server.load_maintenance(now=1000.0)
    assert server._maintenance_until == 0.0


# ---------------- clock jumps after a boot (2026-12-05) ----------------
# The Watchdog Pi has no RTC. After each (power) reboot its clock started at 10 June and NTP stepped it forward by
# 15,411,987 s about 30 s later. That produced "Watchdog Pi clock differs ... by 15411991 s", "Still open (4281 h)"
# for every open issue, and "Resolved ... (was open 4281 h)".

STEP = 15_411_987.0
BOOT = NOW - STEP                     # what the Pi's clock says right after a boot


def test_a_clock_jump_shifts_open_issues_instead_of_sending_reminders():
    m, sent, _, _ = make_manager(remind=4 * 3600)
    issue = Issue("self_power", "warn", "Watchdog Pi power", "under-voltage right now")
    m.update([issue], BOOT, mono=100.0)
    assert len(sent) == 1
    m.update([issue], BOOT + STEP + 30, mono=130.0)          # NTP stepped the clock forward
    assert len(sent) == 1                                     # no "Still open (4281 h)"
    assert m.open["self_power"]["first"] == pytest.approx(BOOT + STEP)
    m.update([], BOOT + STEP + 90, mono=190.0)
    assert sent[-1][1] == "Resolved: Watchdog Pi power (was open 1 min)"


def test_a_backward_jump_is_rebased_too_and_small_drift_is_ignored():
    m, sent, _, _ = make_manager(remind=1000)
    issue = Issue("k", "warn", "T", "x")
    m.update([issue], NOW, mono=0.0)
    m.update([issue], NOW + 50, mono=60.0)                    # 10 s of drift: not a jump
    assert m.open["k"]["first"] == NOW
    m.update([issue], NOW - 10_000, mono=120.0)               # clock went back
    assert m.open["k"]["first"] == pytest.approx(NOW - 10_110)   # moved by the 10,110 s jump; 10 s drift kept
    assert len(sent) == 1


def test_without_a_monotonic_reading_nothing_is_shifted():
    m, sent, _, _ = make_manager(remind=100)
    issue = Issue("k", "warn", "T", "x")
    m.update([issue], NOW)
    m.update([issue], NOW + 150)                              # tests with one fake clock: a plain reminder
    assert len(sent) == 2 and "Still open" in sent[1][1]


def test_one_poll_with_a_wrong_clock_does_not_alert_but_a_lasting_one_does():
    obs, sent = make_observer(api=lambda: readiness(generated_at=iso(NOW)))
    obs.cycle(0, BOOT, True, True, True, False, mono=10.0)    # just booted: clock months behind
    obs.cycle(1, NOW + 60, True, True, True, False, mono=70.0)  # NTP fixed it before the next poll
    assert sent == []
    obs2, sent2 = make_observer(api=lambda: readiness(generated_at=iso(NOW)))
    obs2.cycle(0, BOOT, True, True, True, False, mono=10.0)
    obs2.cycle(1, BOOT + 60, True, True, True, False, mono=70.0)  # still wrong a poll later: a real problem
    assert len(sent2) == 1 and "Watchdog Pi clock" in sent2[0][1]


def test_the_reboot_of_2026_12_05_replayed_sends_nothing_new():
    """Power was already announced before the reboot; the Pi reboots, boots in June, then NTP steps the clock."""
    before = AlertManager(lambda t, b: None)
    power = selfcheck.evaluate_self(0x50005, (10**10, 10**11))
    before.update(power, NOW - 3600)
    saved = before.state()
    obs, sent = make_observer(api=lambda: readiness(generated_at=iso(NOW)), throttled=0x50005)
    obs.load(saved, BOOT)                                     # restored with the boot clock
    obs.cycle(0, BOOT + 5, True, True, True, False, mono=5.0)
    obs.cycle(1, NOW + 30, True, True, True, False, mono=35.0)   # NTP step
    obs.cycle(2, NOW + 90, True, True, True, False, mono=95.0)
    assert sent == []                                         # no clock alert, no "Still open (4281 h)", no "Resolved"


# ---------------- daily heartbeat (alert-only) ----------------

def hb_status(sent_ago_s):
    return {"daily_heartbeat": {"last_sent_at": iso(NOW - sent_ago_s)}}


def test_heartbeat_ok_within_30h():
    assert hm.heartbeat_issue(hb_status(29 * 3600), NOW) is None


def test_heartbeat_missing_after_30h():
    issue = hm.heartbeat_issue(hb_status(31 * 3600), NOW)
    assert issue and issue.key == "heartbeat_missing" and issue.severity == "warn" and "31 h" in issue.text


@pytest.mark.parametrize("status", [None, {}, {"daily_heartbeat": {}}, {"daily_heartbeat": {"last_sent_at": None}},
                                    {"daily_heartbeat": {"last_sent_at": "garbage"}}])
def test_heartbeat_quiet_when_unknown(status):
    assert hm.heartbeat_issue(status, NOW) is None


def test_fetch_system_status_none_on_failure():
    def boom(*a, **k):
        raise RuntimeError("down")
    assert hm.fetch_system_status(get=boom) is None


def test_observer_raises_the_issue_after_confirmation_and_only_on_the_api():
    sent = []
    ready = {"ready": True, "generated_at": iso(NOW)}
    obs = Observer(lambda t, b: sent.append((t, b)), fetch_api=lambda: ready, fetch_gate=lambda now: None,
                   read_throttled=lambda: 0, read_disk=lambda: None, fetch_status=lambda: hb_status(40 * 3600),
                   email_fail_fn=lambda b: None, email_clear_fn=lambda: None, poll_cycles=1, confirm_polls=2, self_cycles=999)
    for i in range(3):
        obs.cycle(i, NOW + i, True, True, True, False)
    assert any("Daily heartbeat" in b for _, b in sent)
    sent.clear()
    obs2 = Observer(lambda t, b: sent.append((t, b)), fetch_api=lambda: None, fetch_gate=lambda now: ready,
                    read_throttled=lambda: 0, read_disk=lambda: None, fetch_status=lambda: hb_status(40 * 3600),
                    email_fail_fn=lambda b: None, email_clear_fn=lambda: None, poll_cycles=1, confirm_polls=2, self_cycles=999)
    for i in range(3):
        obs2.cycle(i, NOW + i, True, False, True, False)
    assert not any("Daily heartbeat" in b for _, b in sent)
