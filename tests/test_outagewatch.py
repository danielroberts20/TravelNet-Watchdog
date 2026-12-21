"""Outage watch: classification, the recovery push, restart carry-over and that it never raises."""
import json

from outagewatch import OutageWatch, human

T0 = 1_800_000_000.0


def make(tmp_path, uptime=100_000.0, **kw):
    pushes = []
    w = OutageWatch(lambda t, b: pushes.append((t, b)), str(tmp_path / "o.jsonl"), str(tmp_path / "open.json"),
                    uptime=lambda: uptime, **kw)
    return w, pushes


def run(w, cycles, start=0, step=63):
    """cycles: list of (internet_ok, lan_ok)."""
    for i, (inet, lan) in enumerate(cycles, start):
        w.observe(T0 + i * step, 1000.0 + i * step, inet, lan)


def test_internet_only_outage_pushes_once_when_it_ends(tmp_path):
    w, pushes = make(tmp_path)
    run(w, [(True, True)] * 2 + [(False, True)] * 60 + [(True, True)] * 3)
    assert len(pushes) == 1
    title, body = pushes[0]
    assert "internet only" in body and "not a power cut" in body and "1 h" in body
    rec = json.loads((tmp_path / "o.jsonl").read_text().splitlines()[-1])
    assert rec["kind"] == "internet_only" and not (tmp_path / "open.json").exists()


def test_a_blip_shorter_than_the_confirm_window_is_ignored(tmp_path):
    w, pushes = make(tmp_path)
    run(w, [(True, True), (False, True), (False, True), (True, True), (True, True)])
    assert pushes == [] and w.open is None


def test_lan_loss_during_the_outage_is_possible_power(tmp_path):
    w, pushes = make(tmp_path)
    run(w, [(False, True)] * 4 + [(False, False)] * 2 + [(False, True)] * 3 + [(True, True)] * 2)
    assert "power or the router may have gone" in pushes[0][1]


def test_watchdog_uptime_shorter_than_the_outage_means_power(tmp_path):
    w, pushes = make(tmp_path, uptime=600.0)
    run(w, [(False, True)] * 40 + [(True, True)] * 2)          # ~40 min outage, Pi up only 10 min
    assert "rebooted" in pushes[0][1] and "power cut" in pushes[0][1]


def test_restart_mid_outage_carries_on_and_a_fresh_boot_is_power(tmp_path):
    w, _ = make(tmp_path)
    run(w, [(False, True)] * 5)
    assert (tmp_path / "open.json").exists()
    w2, pushes = make(tmp_path, uptime=60.0)                  # new process, just booted
    w2.load()
    assert w2.open and w2.open["watchdog_rebooted"]
    run(w2, [(True, True)] * 2, start=10)
    assert "power cut" in pushes[0][1]


def test_service_restart_without_reboot_is_possible_power(tmp_path):
    w, _ = make(tmp_path)
    run(w, [(False, True)] * 5)
    w2, pushes = make(tmp_path, uptime=50_000.0)
    w2.load()
    run(w2, [(True, True)] * 2, start=10)
    assert "may have gone" in pushes[0][1]


def test_a_failing_push_or_bad_input_never_raises(tmp_path):
    def boom(t, b):
        raise RuntimeError("x")
    w = OutageWatch(boom, str(tmp_path / "o.jsonl"), str(tmp_path / "open.json"), uptime=lambda: 1e6)
    run(w, [(False, True)] * 4 + [(True, True)] * 2)
    w.observe("bad", None, None, None)


def test_human_durations():
    assert human(None) == "an unknown time" and human(30) == "1 min" and human(8 * 3600 + 240) == "8 h 4 min"
