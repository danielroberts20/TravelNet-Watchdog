"""Data-gap watch: stream ages, limits, and how the observer confirms, reminds, resolves and survives a restart."""
from datetime import datetime, timedelta, timezone

import datawatch
from alerting import Issue
from observer import Observer

NOW = 1_800_000_000.0
SERVER_NOW = datetime(2026, 12, 12, 6, 0, 0, tzinfo=timezone.utc)
LIMITS = {"location_overland": 8, "health": 36, "transactions": 21 * 24, "fx_rates": 5 * 24}


def ts(hours_ago: float) -> str:
    return (SERVER_NOW - timedelta(hours=hours_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def status(overland=0.1, health=2, transactions=100, fx="2026-12-11", generated=None):
    return {
        "generated_at": generated or SERVER_NOW.strftime("%Y-%m-%d %H:%M:%S UTC"),
        "last_upload": {"location_overland": ts(overland) if overland is not None else None,
                        "health": ts(health) if health is not None else None,
                        "transactions": ts(transactions) if transactions is not None else None,
                        "fx_rates": fx, "location_shortcuts": None, "workouts": None},
    }


# ---------------- evaluation ----------------

def test_fresh_data_raises_nothing():
    assert datawatch.evaluate(status(), LIMITS) == []


def test_stale_stream_raises_a_warning_that_names_it_and_the_limit():
    issues = datawatch.evaluate(status(overland=9), LIMITS)
    assert [i.key for i in issues] == ["data_gap_location_overland"]
    assert issues[0].severity == "warn" and "GPS (Overland)" in issues[0].text
    assert "9 h" in issues[0].text and "limit 8 h" in issues[0].text
    assert issues[0].remind_s == 24 * 3600


def test_exactly_at_the_limit_is_not_a_gap():
    assert datawatch.evaluate(status(overland=8), LIMITS) == []


def test_stream_with_no_data_is_not_flagged():
    assert datawatch.evaluate(status(overland=None, health=None, transactions=None), LIMITS) == []


def test_bare_date_gets_a_day_of_slack():
    # fx_rates 2026-12-08 is 4 days before the server's date: within the 5-day limit even counted from midnight + 1 day
    assert datawatch.evaluate(status(fx="2026-12-08"), LIMITS) == []
    assert [i.key for i in datawatch.evaluate(status(fx="2026-12-05"), LIMITS)] == ["data_gap_fx_rates"]


def test_age_uses_the_servers_clock_not_the_local_one():
    # the server says it is 2026-12-12 06:00; data from 03:00 is 3 h old whatever the Watchdog Pi's date is
    ages = datawatch.stream_ages(status(overland=3))
    assert 3 * 3600 - 1 <= ages["location_overland"] <= 3 * 3600 + 1


def test_unreadable_payloads_are_ignored_not_alerted():
    for bad in ({}, {"generated_at": "nonsense", "last_upload": {}}, {"generated_at": "2026-12-12 06:00:00 UTC"},
                {"generated_at": "2026-12-12 06:00:00 UTC", "last_upload": "x"}):
        assert datawatch.evaluate(bad, LIMITS) == []
        assert datawatch.summary(bad, LIMITS) == {"known": False}


def test_garbage_timestamp_in_one_stream_is_treated_as_no_data():
    s = status()
    s["last_upload"]["health"] = "not a time"
    assert datawatch.evaluate(s, LIMITS) == []


def test_fetch_status_returns_none_on_any_failure():
    def boom(*a, **k):
        raise OSError("down")
    assert datawatch.fetch_status(get=boom) is None


# ---------------- observer wiring ----------------

def make(statuses, confirm=2, **kw):
    """Observer whose data poll reads `statuses["now"]`; host polling and self-checks are inert."""
    sent = []
    obs = Observer(lambda t, b: sent.append((t, b)), fetch_api=lambda: None, fetch_gate=lambda now: None,
                   read_throttled=lambda: 0, read_disk=lambda: (10**10, 10**11),
                   email_fail_fn=lambda b: None, email_clear_fn=lambda: None,
                   poll_cycles=10**9, confirm_polls=confirm, self_cycles=10**9,
                   fetch_data=lambda: statuses["now"], data_cycles=1, data_limits=LIMITS, **kw)
    return obs, sent


def run(obs, n, start=0, maintenance=False, lan_ok=True, api_ok=True):
    for i in range(start, start + n):
        obs.cycle(i, NOW + i * 60, lan_ok, api_ok, True, maintenance)


def test_gap_needs_two_polls_then_alerts_once_then_resolves():
    st = {"now": status(overland=12)}
    obs, sent = make(st)
    run(obs, 1)
    assert sent == []                                   # one poll could be a blip
    run(obs, 3, start=1)
    assert len(sent) == 1 and "Data gap" in sent[0][1] and "GPS (Overland)" in sent[0][1]
    st["now"] = status(overland=0.1)
    run(obs, 1, start=4)
    assert "Resolved: Data gap" in sent[-1][1]
    assert obs.alerts.open == {}


def test_unreadable_status_neither_raises_nor_resolves():
    st = {"now": status(overland=12)}
    obs, sent = make(st)
    run(obs, 2)
    assert len(sent) == 1
    st["now"] = None                                    # the API stopped answering: the ladder owns that case
    run(obs, 5, start=2)
    assert len(sent) == 1 and "data_gap_location_overland" in obs.alerts.open
    st["now"] = {"generated_at": "bad"}
    run(obs, 2, start=7)
    assert len(sent) == 1 and "data_gap_location_overland" in obs.alerts.open


def test_no_poll_while_the_api_is_down_or_in_maintenance():
    st = {"now": status(overland=12)}
    obs, sent = make(st)
    run(obs, 5, api_ok=False)
    run(obs, 5, start=5, lan_ok=False)
    run(obs, 5, start=10, maintenance=True)
    assert sent == [] and obs.data == {"known": False}


def test_reminder_is_daily_not_every_four_hours():
    st = {"now": status(overland=12)}
    obs, sent = make(st)
    run(obs, 2)
    assert len(sent) == 1
    obs.cycle(2, NOW + 6 * 3600, True, True, True, False)
    assert len(sent) == 1                               # six hours later: still quiet
    obs.cycle(3, NOW + 25 * 3600, True, True, True, False)
    assert len(sent) == 2 and sent[1][1].startswith("Still open")


def test_restart_does_not_announce_again_or_resolve_a_gap_that_is_still_open():
    st = {"now": status(overland=12)}
    obs, sent = make(st)
    run(obs, 2)
    saved = obs.state()
    assert len(sent) == 1

    obs2, sent2 = make(st)                              # the service restarted
    obs2.load(saved, NOW + 200)
    obs2.cycle(0, NOW + 200, True, True, True, False)   # seeded as open, confirmed
    obs2.cycle(1, NOW + 260, True, True, True, False)
    assert sent2 == [] and "data_gap_location_overland" in obs2.alerts.open


def test_restart_keeps_host_and_data_issues_apart():
    """A host poll after a restart replaces the host issues but must not drop a seeded data gap (or the reverse)."""
    obs, _ = make({"now": status()})
    saved = {"open": {
        "disk_low": {"first": NOW, "last": NOW, "severity": "critical", "title": "Disk space", "text": "x", "announce": True},
        "data_gap_health": {"first": NOW, "last": NOW, "severity": "warn", "title": "Data gap", "text": "y", "announce": True},
    }}
    obs.load(saved, NOW + 10)
    assert {i.key for i in obs._data_issues} == {"data_gap_health"}
    assert {i.key for i in obs._host_issues} == {"disk_low"}


def test_summary_exposes_ages_and_limits_for_the_status_page():
    obs, _ = make({"now": status(overland=2)})
    run(obs, 1)
    assert obs.data["known"] and obs.data["streams"]["location_overland"]["limit_h"] == 8
    assert 7000 <= obs.data["streams"]["location_overland"]["age_s"] <= 7400


def test_issue_type_is_the_shared_one():
    assert isinstance(datawatch.evaluate(status(overland=12), LIMITS)[0], Issue)
