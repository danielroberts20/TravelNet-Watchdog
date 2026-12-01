"""WD-C: flow check needs COMPLETED runs; Tailscale self-heal only when the local daemon is sick; LAN host used."""
import os
import sys
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import checks


def _runs(**counts):
    out = []
    for t, n in counts.items():
        out += [{"name": "f", "state_type": t.upper(), "state_name": t.title()}] * n
    return out


# --- WD-008 ---

def test_only_failed_runs_is_unhealthy():
    ok, detail = checks.evaluate_flow_runs(_runs(failed=3))
    assert not ok and "no COMPLETED" in detail


def test_one_completed_run_is_healthy():
    assert checks.evaluate_flow_runs(_runs(completed=1, failed=2))[0] is True


def test_no_runs_is_unhealthy():
    assert checks.evaluate_flow_runs([])[0] is False


def test_mostly_failing_big_sample_is_unhealthy_even_with_a_completed_run():
    ok, detail = checks.evaluate_flow_runs(_runs(completed=1, crashed=4, failed=9))
    assert not ok and "failing" in detail


def test_small_failing_sample_is_not_flagged_as_failing():
    assert checks.evaluate_flow_runs(_runs(completed=1, failed=5))[0] is True


def test_prefect_flow_check_uses_evaluator_and_asks_for_a_wider_sample():
    resp = mock.Mock(status_code=200)
    resp.json.return_value = _runs(failed=2)
    with mock.patch.object(checks.requests, "post", return_value=resp) as post:
        ok, _ = checks.check_prefect_recent_flow()
    assert ok is False
    assert post.call_args.kwargs["json"]["limit"] == checks.FLOW_SAMPLE


# --- WD-013 ---

def _ping(results):
    return mock.patch.object(checks, "_do_tailscale_ping", side_effect=results)


def test_failed_ping_with_healthy_local_daemon_does_not_restart():
    with _ping([(False, "no ping")]), mock.patch.object(checks, "_local_tailscaled_healthy", return_value=True), \
         mock.patch.object(checks.subprocess, "run") as run, mock.patch.object(checks.time, "sleep") as sleep:
        assert checks.check_tailscale_ping() == (False, "no ping")
    run.assert_not_called()
    sleep.assert_not_called()


def test_unhealthy_local_daemon_is_restarted_then_rechecked(monkeypatch):
    monkeypatch.setattr(checks, "_last_tailscale_restart", float("-inf"))
    with _ping([(False, "no ping"), (True, "ok")]), \
         mock.patch.object(checks, "_local_tailscaled_healthy", return_value=False), \
         mock.patch.object(checks.subprocess, "run") as run, mock.patch.object(checks.time, "sleep"):
        assert checks.check_tailscale_ping() == (True, "ok")
    assert run.call_args.args[0] == ["sudo", "systemctl", "restart", "tailscaled"]


def test_restart_is_limited_to_once_an_hour(monkeypatch):
    monkeypatch.setattr(checks, "_last_tailscale_restart", float("-inf"))
    with _ping([(False, "x"), (False, "x"), (False, "x")]), \
         mock.patch.object(checks, "_local_tailscaled_healthy", return_value=False), \
         mock.patch.object(checks.subprocess, "run") as run, mock.patch.object(checks.time, "sleep"):
        checks.check_tailscale_ping()      # restarts
        checks.check_tailscale_ping()      # within the hour: no second restart
    assert run.call_count == 1


def test_local_daemon_health_reads_backend_state():
    good = mock.Mock(stdout='{"BackendState": "Running"}')
    bad = mock.Mock(stdout='{"BackendState": "Stopped"}')
    with mock.patch.object(checks.subprocess, "run", return_value=good):
        assert checks._local_tailscaled_healthy() is True
    with mock.patch.object(checks.subprocess, "run", return_value=bad):
        assert checks._local_tailscaled_healthy() is False
    with mock.patch.object(checks.subprocess, "run", side_effect=FileNotFoundError):
        assert checks._local_tailscaled_healthy() is False


# --- WD-014 ---

def test_prefect_serve_check_uses_lan_host_and_batchmode():
    with mock.patch.object(checks, "TRAVELNET_LAN_HOST", "192.168.1.50"), \
         mock.patch.object(checks.subprocess, "run", return_value=mock.Mock(returncode=0, stdout=b"ok", stderr=b"")) as run:
        checks.check_prefect_serve()
    cmd = run.call_args.args[0]
    assert any(a.endswith("@192.168.1.50") for a in cmd) and "BatchMode=yes" in cmd


def test_log_mirror_uses_lan_host_and_batchmode():
    import log_mirror
    with mock.patch.object(log_mirror, "TRAVELNET_LAN_HOST", "192.168.1.50"), \
         mock.patch.object(log_mirror.subprocess, "run", return_value=mock.Mock(returncode=0, stdout="x", stderr="")) as run:
        log_mirror.mirror_travelnet_logs()
    cmd = run.call_args_list[0].args[0]
    assert any(a.endswith("@192.168.1.50") for a in cmd) and "BatchMode=yes" in cmd


# --- WD-017 ---

def test_dead_threshold_settings_are_gone():
    import config
    for name in ("CLOUDFLARE_FAIL_THRESHOLD", "SHELLY_FAIL_THRESHOLD", "PREFECT_FAIL_THRESHOLD"):
        assert not hasattr(config, name)
