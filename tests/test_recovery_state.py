"""Saved escalation state and the cap on automatic power cycles."""
import json
import logging
import os

import pytest

import recovery_state as rs

NOW = 1_800_000_000.0


# ---- file handling ------------------------------------------------------------------------------------------------

def test_missing_corrupt_or_non_object_files_load_as_empty(tmp_path):
    assert rs.load_state(str(tmp_path / "nope.json")) == {}
    bad = tmp_path / "bad.json"; bad.write_text("{not json")
    assert rs.load_state(str(bad)) == {}
    arr = tmp_path / "arr.json"; arr.write_text("[1, 2]")
    assert rs.load_state(str(arr)) == {}
    empty = tmp_path / "empty.json"; empty.write_text("")
    assert rs.load_state(str(empty)) == {}              # what a power cut mid-write used to leave


def test_save_is_atomic_and_round_trips(tmp_path):
    path = str(tmp_path / "state.json")
    assert rs.save_state(path, {"consecutive_failures": 7, "saved_at": NOW})
    assert rs.load_state(path) == {"consecutive_failures": 7, "saved_at": NOW}
    assert [p.name for p in tmp_path.iterdir()] == ["state.json"]      # no temp file left behind


def test_save_failure_is_swallowed(tmp_path, caplog):
    with caplog.at_level(logging.WARNING):
        assert rs.save_state(str(tmp_path / "missing-dir" / "state.json"), {"a": 1}) is False
    assert "Could not save" in caplog.text


# ---- restoring -------------------------------------------------------------------------------------------------------

FRESH = {"saved_at": NOW - 60, "consecutive_failures": 9, "ssh_failures": 4, "notified_watchdog": True,
         "last_recovery_at": NOW - 120, "power_cycles": 2, "last_power_cycle_at": NOW - 120,
         "final_alert_at": NOW - 30, "notified_final": True, "cert_notified": {"api": "warn"}}


def test_recent_state_is_restored_in_full():
    r = rs.restore(FRESH, NOW, 900)
    assert (r["consecutive_failures"], r["ssh_failures"], r["notified_watchdog"]) == (9, 4, True)
    assert (r["power_cycles"], r["notified_final"]) == (2, True)
    assert r["cert_notified"] == {"api": "warn"}


def test_stale_state_drops_the_outage_counters_but_keeps_the_power_cycle_bookkeeping():
    r = rs.restore({**FRESH, "saved_at": NOW - 3600}, NOW, 900)
    assert (r["consecutive_failures"], r["ssh_failures"], r["notified_watchdog"]) == (0, 0, False)
    assert r["cert_notified"] == {}
    assert (r["power_cycles"], r["last_power_cycle_at"], r["notified_final"]) == (2, NOW - 120, True)


def test_a_clock_that_is_behind_at_boot_counts_as_fresh_and_cannot_block_the_cooldown():
    # no RTC: the clock reads June until NTP syncs, so saved times are "in the future"
    behind = NOW - 150 * 86400
    r = rs.restore(FRESH, behind, 900)
    assert r["consecutive_failures"] == 9                      # restored, not discarded
    assert r["last_recovery_at"] <= behind                     # clamped: cooldown not stuck waiting for a future date
    assert r["last_power_cycle_at"] <= behind and r["final_alert_at"] <= behind


def test_garbage_values_fall_back_to_defaults():
    r = rs.restore({"saved_at": NOW, "consecutive_failures": "lots", "power_cycles": True, "notified_ssh": 1,
                    "last_recovery_at": None, "cert_notified": "x"}, NOW, 900)
    assert (r["consecutive_failures"], r["power_cycles"], r["notified_ssh"], r["last_recovery_at"]) == (0, 0, False, 0.0)
    assert r["cert_notified"] == {}


def test_no_saved_file_starts_clean():
    r = rs.restore({}, NOW, 900)
    assert r["consecutive_failures"] == 0 and r["power_cycles"] == 0 and r["notified_final"] is False


# ---- the cap ---------------------------------------------------------------------------------------------------------

def test_cap_allows_up_to_the_limit_then_stops():
    count, last = 0, 0.0
    for expected in (1, 2):
        decision, count = rs.power_cycle_decision(count, last, NOW, 2, 86400)
        assert (decision, count) == ("go", expected)
        last = NOW
    assert rs.power_cycle_decision(count, last, NOW + 300, 2, 86400) == ("capped", 2)


def test_allowance_comes_back_after_the_rearm_period():
    assert rs.power_cycle_decision(2, NOW, NOW + 86400 + 1, 2, 86400) == ("go", 1)
    assert rs.power_cycle_decision(2, NOW, NOW + 86400 - 1, 2, 86400) == ("capped", 2)


def test_a_zero_cap_never_cycles_automatically():
    assert rs.power_cycle_decision(0, 0.0, NOW, 0, 86400) == ("capped", 0)


class TestStartAlertDue:
    def test_never_sent_is_due(self):
        assert rs.start_alert_due(0.0, 1000.0, 3600)

    def test_recent_is_quiet_old_is_due(self):
        assert not rs.start_alert_due(1000.0, 1000.0 + 600, 3600)
        assert rs.start_alert_due(1000.0, 1000.0 + 3600, 3600)

    def test_future_saved_time_is_clamped_so_a_lagging_clock_stays_quiet(self):
        out = rs.restore({"saved_at": 5000.0, "last_start_alert_at": 9_999_999.0}, 5100.0, 900)
        assert out["last_start_alert_at"] == 5100.0
        assert not rs.start_alert_due(out["last_start_alert_at"], 5100.0, 3600)
