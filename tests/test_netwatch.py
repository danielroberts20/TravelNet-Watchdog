"""Network watch: Tailscale and DNS issues, their quiet rules, and how the observer carries them across a restart."""
import time

import netwatch
from netwatch import NetWatch
from observer import Observer

NOW = 1_800_000_000.0


# ---------------- DNS check ----------------

def test_dns_ok_when_the_resolver_answers():
    ok, detail = netwatch.check_dns("example.test", resolve=lambda h, p: [("addr",)])
    assert ok and "1 address" in detail


def test_dns_fails_on_error_empty_answer_and_timeout():
    def nxdomain(h, p):
        raise OSError("no such host")
    assert netwatch.check_dns("example.test", resolve=nxdomain) == (False, "OSError")
    assert netwatch.check_dns("example.test", resolve=lambda h, p: []) == (False, "no addresses")

    def hang(h, p):
        time.sleep(1)
    ok, detail = netwatch.check_dns("example.test", resolve=hang, timeout=0.05)
    assert not ok and "timed out" in detail


def test_dns_with_no_host_configured_is_not_a_failure():
    assert netwatch.check_dns("")[0] is True


# ---------------- NetWatch rules ----------------

def test_tailscale_needs_five_bad_cycles_then_clears_on_one_good():
    n = NetWatch(tailscale_cycles=5)
    for _ in range(4):
        assert n.update(True, True, False, True) == []
    issues = n.update(True, True, False, True)
    assert [i.key for i in issues] == ["net_tailscale"] and issues[0].severity == "warn"
    assert n.update(True, True, True, True) == []


def test_tailscale_is_not_judged_while_the_lan_or_internet_is_down():
    n = NetWatch(tailscale_cycles=2)
    for _ in range(10):
        assert n.update(True, False, False, True) == []         # host down: the ladder owns that
        assert n.update(False, True, False, True) == []
    assert n.update(True, True, False, True) == []              # nothing counted so far
    assert [i.key for i in n.update(True, True, False, True)] == ["net_tailscale"]


def test_an_open_alert_survives_cycles_that_cannot_be_judged():
    n = NetWatch(tailscale_cycles=2)
    n.update(True, True, False, True)
    assert n.update(True, True, False, True)
    assert n.update(True, False, False, True)                   # LAN blip: still reported, not reset
    assert n.update(True, True, True, True) == []               # judged healthy: cleared


def test_dns_only_judged_while_the_internet_is_up():
    n = NetWatch(dns_cycles=3)
    for _ in range(6):
        assert n.update(False, True, True, False) == []
    for _ in range(2):
        assert n.update(True, True, True, False) == []
    assert [i.key for i in n.update(True, True, True, False)] == ["net_dns"]


def test_unknown_signal_changes_nothing():
    n = NetWatch(tailscale_cycles=1, dns_cycles=1)
    assert n.update(True, True, None, None) == []


# ---------------- observer wiring ----------------

def make(dns=lambda host: (True, "ok")):
    sent = []
    obs = Observer(lambda t, b: sent.append((t, b)), fetch_api=lambda: None, fetch_gate=lambda now: None,
                   read_throttled=lambda: 0, read_disk=lambda: (10**10, 10**11),
                   email_fail_fn=lambda b: None, email_clear_fn=lambda: None,
                   poll_cycles=10**9, confirm_polls=2, self_cycles=10**9,
                   fetch_data=lambda: None, data_cycles=10**9, check_dns=dns, dns_host="api.example.test")
    return obs, sent


def run(obs, n, start=0, tailscale_ok=True, internet_ok=True, lan_ok=True, maintenance=False):
    for i in range(start, start + n):
        obs.cycle(i, NOW + i * 60, lan_ok, True, True, maintenance, internet_ok=internet_ok, tailscale_ok=tailscale_ok)


def test_tailscale_outage_alerts_once_then_resolves():
    obs, sent = make()
    run(obs, 4, tailscale_ok=False)
    assert sent == []
    run(obs, 1, start=4, tailscale_ok=False)
    assert len(sent) == 1 and "Tailscale" in sent[0][1]
    run(obs, 3, start=5, tailscale_ok=False)
    assert len(sent) == 1                                       # no repeat within the reminder window
    run(obs, 1, start=8, tailscale_ok=True)
    assert "Resolved: Tailscale" in sent[-1][1]


def test_dns_failure_alerts_after_three_checks():
    results = iter([(False, "OSError")] * 100)
    obs, sent = make(dns=lambda host: next(results))
    run(obs, 12)                                                # DNS is resolved every 3rd cycle: 4 checks
    assert len(sent) == 1 and "DNS" in sent[0][1]


def test_no_network_alerts_during_maintenance():
    obs, sent = make(dns=lambda host: (False, "OSError"))
    run(obs, 30, tailscale_ok=False, maintenance=True)
    assert sent == []


def test_restart_does_not_resolve_or_reannounce_an_open_network_issue():
    obs, sent = make()
    run(obs, 5, tailscale_ok=False)
    saved = obs.state()
    assert len(sent) == 1

    obs2, sent2 = make()
    obs2.load(saved, NOW + 400)
    run(obs2, 3, start=6, tailscale_ok=False)
    assert sent2 == [] and "net_tailscale" in obs2.alerts.open
    run(obs2, 1, start=9, tailscale_ok=True)
    assert "Resolved: Tailscale" in sent2[-1][1]


def test_observer_still_works_when_the_loop_passes_no_network_signals():
    obs, sent = make()
    for i in range(20):
        obs.cycle(i, NOW + i * 60, True, True, True, False)
    assert sent == []
