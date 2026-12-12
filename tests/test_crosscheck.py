"""Cross-check of the host monitor: what counts as a disagreement, when it is NOT one, and how the observer carries it."""
import json
from types import SimpleNamespace

import crosscheck
import host_monitor
from crosscheck import CrossCheck, XCHECK_PREFIX
from observer import Observer

T0 = 1_800_000_000.0
CONTAINERS = ["travelnet", "trevor"]
MOUNTS = ["/mnt/ssd", "/mnt/linux"]


def probe(t=T0, running=("travelnet", "trevor"), ssd=True, hdd=True, disk=50.0, backup=5.0, backup_unreadable=False):
    b = {"newest_age_h": backup}
    if backup_unreadable:
        b = {"newest_age_h": None, "unreadable": True}
    return {"schema": 1, "generated_at": t,
            "mounts": {"/mnt/ssd": {"mounted": ssd, "used_pct": disk if ssd else None},
                       "/mnt/linux": {"mounted": hdd, "used_pct": 10.0 if hdd else None},
                       "/": {"mounted": True, "used_pct": 40.0}},
            "backup": b, "running": list(running) if running is not None else None}


def host(generated=T0 + 600, keys=(), state="ok", maintenance=False, crashed=(), known=True):
    return {"known": known, "report_state": state, "report_generated": generated, "report_maintenance": maintenance,
            "alert_keys": list(keys), "crashed_checks": list(crashed)}


def cc(**kw):
    return CrossCheck(CONTAINERS, MOUNTS, disk_crit_pct=90, backup_max_h=36, margin_s=120, confirm=2, **kw)


def run(c, probes_hosts):
    out = []
    for p, h in probes_hosts:
        out = c.update(p, h)
    return out


# ---------------- what the probe counts as a condition ----------------

def test_a_healthy_probe_sees_nothing():
    assert cc().conditions(probe()) == {}


def test_each_condition_maps_to_the_monitors_own_alert_key():
    c = cc()
    got = c.conditions(probe(running=("travelnet",), ssd=False, disk=95, backup=40))
    assert set(got) == {"container_trevor", "mount_/mnt/ssd", "backup"}      # /mnt/ssd is unmounted, so no disk % to judge
    assert got["container_trevor"][0] == "critical" and got["backup"][0] == "warn"
    assert set(cc().conditions(probe(disk=95))) == {"disk_/mnt/ssd"}
    assert cc().conditions(probe(backup=None))["backup"][1] == "there are no database backups"


def test_unknowns_are_not_conditions():
    assert cc().conditions(probe(running=None)) == {}                     # docker unreadable
    assert cc().conditions(probe(backup_unreadable=True)) == {}           # backup dir unreadable
    assert cc().conditions(probe(disk=89.9)) == {}                        # below the critical line


# ---------------- agreement and disagreement ----------------

def test_monitor_that_lists_the_condition_is_agreement_not_an_issue():
    c = cc()
    out = run(c, [(probe(T0, running=("travelnet",)), host(T0 + 600, keys=["container_trevor"]))] * 3)
    assert out == [] and c.last["seen"] == ["container_trevor"]


def test_condition_the_monitor_does_not_list_becomes_an_issue_after_two_confirming_probes():
    c = cc()
    p1, p2, p3 = (probe(T0 + i * 300, running=("travelnet",)) for i in range(3))
    h = host(T0 + 600)                                              # report generated after the first sighting + margin
    assert c.update(p1, h) == []                                    # first sighting
    assert c.update(p2, h) == []                                    # one disagreement, not yet confirmed
    out = c.update(p3, h)
    assert [i.key for i in out] == ["xcheck_container_trevor"]
    assert out[0].severity == "critical" and "trevor is not running" in out[0].text and "container_trevor" in out[0].text


def test_a_report_older_than_the_first_sighting_is_not_a_verdict():
    """The monitor runs every 15 minutes: a report from before the condition began cannot have listed it."""
    c = cc()
    old = host(T0 - 60)
    out = run(c, [(probe(T0 + i * 300, running=("travelnet",)), old) for i in range(5)])
    assert out == []


def test_report_inside_the_margin_after_first_sighting_is_not_a_verdict():
    c = cc()
    h = host(T0 + 60)                                                # only 60 s after: inside the 120 s margin
    assert run(c, [(probe(T0 + i * 300, running=("travelnet",)), h) for i in range(4)]) == []


def test_issue_clears_when_the_monitor_catches_up_or_the_condition_ends():
    c = cc()
    ps = [probe(T0 + i * 300, running=("travelnet",)) for i in range(3)]
    run(c, [(p, host(T0 + 600)) for p in ps])
    assert [i.key for i in c.update(probe(T0 + 900, running=("travelnet",)), host(T0 + 900, keys=["container_trevor"]))] == []
    c2 = cc()
    run(c2, [(p, host(T0 + 600)) for p in ps])
    assert c2.update(probe(T0 + 900), host(T0 + 600)) == []          # trevor is back


def test_warn_issue_for_a_backup_and_critical_for_a_missing_mount():
    c = cc()
    out = run(c, [(probe(T0 + i * 300, backup=50, hdd=False), host(T0 + 600)) for i in range(3)])
    assert {i.key: i.severity for i in out} == {"xcheck_backup": "warn", "xcheck_mount_/mnt/linux": "critical"}
    assert {i.key: i.remind_s for i in out}["xcheck_backup"] == 24 * 3600


def test_crashed_monitor_checks_are_named_in_the_text():
    c = cc()
    out = run(c, [(probe(T0 + i * 300, running=("travelnet",)), host(T0 + 600, crashed=["check_containers"])) for i in range(3)])
    assert "check_containers" in out[0].text


# ---------------- silence is not a verdict ----------------

def stand(c):
    """An established, raised disagreement for trevor."""
    return run(c, [(probe(T0 + i * 300, running=("travelnet",)), host(T0 + 600)) for i in range(3)])


def test_no_probe_answer_changes_nothing():
    c = cc()
    assert len(stand(c)) == 1
    assert [i.key for i in c.update(None, host(T0 + 600))] == ["xcheck_container_trevor"]
    assert c.last["available"] is False
    assert [i.key for i in c.update({"schema": 1}, host())] == ["xcheck_container_trevor"]      # no generated_at


def test_unusable_report_raises_nothing_new_but_keeps_what_stands():
    for h in (host(state="stale"), host(state="missing"), host(state="unreadable"), host(maintenance=True),
              host(known=False), host(generated=None)):
        c = cc()
        out = run(c, [(probe(T0 + i * 300, running=("travelnet",)), h) for i in range(5)])
        assert out == [], h
    c = cc()
    stand(c)
    kept = c.update(probe(T0 + 900, running=("travelnet",)), host(state="stale"))
    assert [i.key for i in kept] == ["xcheck_container_trevor"]


def test_restart_priming_keeps_an_open_issue_without_a_fresh_confirmation_wait():
    c = cc()
    c.prime(["xcheck_container_trevor"])
    out = c.update(probe(T0, running=("travelnet",)), host(T0 + 600))
    assert [i.key for i in out] == ["xcheck_container_trevor"]


# ---------------- fetching the probe ----------------

def test_fetch_probe_uses_the_gate_key_and_the_probe_verb():
    calls = []

    def run_(cmd, **kw):
        calls.append(cmd)
        return SimpleNamespace(returncode=0, stdout="noise\n" + json.dumps(probe()) + "\n")
    got = crosscheck.fetch_probe(run_)
    assert got["schema"] == 1 and calls[0][-1] == "probe" and calls[0][calls[0].index("-i") + 1] == crosscheck.GATE_SSH_KEY


def test_fetch_probe_returns_none_on_any_failure():
    bad = [SimpleNamespace(returncode=126, stdout=""),                       # an older gate without the verb
           SimpleNamespace(returncode=0, stdout="not json"),
           SimpleNamespace(returncode=0, stdout='{"schema": 2}'),
           SimpleNamespace(returncode=0, stdout="[1]")]
    for r in bad:
        assert crosscheck.fetch_probe(lambda *a, **k: r) is None
    def boom(*a, **k):
        raise OSError("ssh")
    assert crosscheck.fetch_probe(boom) is None


# ---------------- host_monitor.summary carries what the cross-check needs ----------------

def test_summary_carries_report_time_alert_keys_and_maintenance():
    r = {"ready": True, "host_report": {"state": "warn", "report": {
        "generated_at": "2026-12-12T11:00:05+00:00", "maintenance": True, "status": "warn",
        "alerts": [{"key": "backup"}, {"key": "disk_/"}, {"nokey": 1}], "crashed_checks": ["check_x"]}}}
    s = host_monitor.summary(r, 0, "api")
    assert s["alert_keys"] == ["backup", "disk_/"] and s["report_maintenance"] is True and s["crashed_checks"] == ["check_x"]
    assert s["report_generated"] == 1797073205.0
    assert host_monitor.summary({"host_report": {"state": "ok", "report": {"generated_at": "junk"}}}, 0, "api")["report_generated"] is None


# ---------------- through the Observer ----------------

class Sink:
    def __init__(self):
        self.pushed = []

    def __call__(self, title, body, *a, **k):
        self.pushed.append((title, body))


def report_for(generated, keys=()):
    return {"ready": True, "host_report": {"state": "ok", "report": {
        "generated_at": __import__("datetime").datetime.fromtimestamp(generated, __import__("datetime").timezone.utc).isoformat(),
        "alerts": [{"key": k} for k in keys], "status": "ok", "maintenance": False}}}


def observer(probes, sink, now_report):
    it = iter(probes)
    return Observer(sink, fetch_api=lambda: now_report(), fetch_gate=lambda now: None, read_throttled=lambda: 0,
                    read_disk=lambda: 0.1, email_fail_fn=lambda b: None, email_clear_fn=lambda: None,
                    poll_cycles=1, confirm_polls=1, self_cycles=99, fetch_data=lambda: None, check_dns=lambda h: (True, "ok"),
                    fetch_probe=lambda: next(it, None), xcheck_cycles=1, xcheck=cc())


def test_observer_raises_a_cross_check_alert_and_resolves_it_when_the_monitor_catches_up():
    sink = Sink()
    state = {"keys": []}
    o = observer([probe(T0 + i * 300, running=("travelnet",)) for i in range(4)] + [probe(T0 + 1500)], sink,
                 lambda: report_for(T0 + 600, state["keys"]))
    for n in range(1, 4):
        o.cycle(n, T0 + n * 300, True, True, True, False)
    assert any("Host monitor disagrees" in b and "trevor" in b for _, b in sink.pushed)
    assert o.xcheck["disagreements"] == ["container_trevor"]
    o.cycle(4, T0 + 1200, True, True, True, False)
    state["keys"] = ["container_trevor"]
    o.cycle(5, T0 + 1500, True, True, True, False)                           # trevor is back
    assert not any(k.startswith(XCHECK_PREFIX) for k in o.alerts.open)


def test_observer_restart_does_not_resolve_or_reannounce_an_open_cross_check_alert():
    sink = Sink()
    o = observer([probe(T0, running=("travelnet",))], sink, lambda: report_for(T0 + 600))
    saved = {"open": {"xcheck_container_trevor": {"severity": "critical", "title": "Host monitor disagrees", "text": "x",
                                                  "first": T0, "last": T0, "announce": True}}}
    o.load(saved, T0)
    assert [i.key for i in o._x_issues] == ["xcheck_container_trevor"] and not o._host_issues
    o.cycle(1, T0 + 60, True, True, True, False)
    assert "xcheck_container_trevor" in o.alerts.open
    assert sink.pushed == []


def test_observer_ignores_a_failing_probe_function_and_respects_maintenance():
    sink = Sink()
    o = observer([], sink, lambda: report_for(T0))
    o._fetch_probe = lambda: (_ for _ in ()).throw(RuntimeError("boom"))
    o.cycle(1, T0, True, True, True, False)                                   # must not raise
    o._fetch_probe = lambda: (_ for _ in ()).throw(AssertionError("must not run in maintenance"))
    o.cycle(2, T0 + 60, True, True, True, True)
