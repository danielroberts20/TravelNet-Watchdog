"""The settings list is an allow-list (no secrets), and self_health degrades to None instead of failing."""
import types

import adminview


def test_settings_show_only_allow_listed_names():
    cfg = types.SimpleNamespace(ACTION_MODE="shadow", WATCHDOG_ADMIN_TOKEN="s3cret", SHELLY_IP="1.2.3.4",
                                FAILURE_THRESHOLD_LADDER=[3, 5], DATA_STALE_HOURS={"a": 1.0}, CERT_WARN_DAYS=21)
    out = adminview.safe_settings(cfg)
    assert out == {"ACTION_MODE": "shadow", "FAILURE_THRESHOLD_LADDER": [3, 5], "DATA_STALE_HOURS": {"a": 1.0}, "CERT_WARN_DAYS": 21}
    assert "s3cret" not in str(out) and "1.2.3.4" not in str(out)


def test_no_allow_listed_name_looks_like_a_secret():
    for name in adminview.SETTINGS:
        assert not set(name.split("_")) & {"TOKEN", "KEY", "SECRET", "PASSWORD", "URL", "IP", "MAC", "AUTH", "ADDR"}, name


def test_self_health_survives_missing_tools():
    def boom(*a, **k):
        raise FileNotFoundError("no such tool")
    out = adminview.self_health(run=boom, now=1000.0)
    assert out["throttled"] is None and out["ntp_synced"] is None and out["version"] is None
    assert out["now"] == 1000.0 and "process_uptime_s" in out


def test_self_health_decodes_throttle_flags():
    def fake(cmd, **k):
        out = {"vcgencmd": "throttled=0x50005\n", "timedatectl": "yes\n", "git": "abc1234\n"}[cmd[0]]
        return types.SimpleNamespace(stdout=out)
    out = adminview.self_health(run=fake)
    assert out["throttled"]["undervoltage_now"] and out["throttled"]["undervoltage_occurred"] and out["throttled"]["raw"] == "0x50005"
    assert out["ntp_synced"] is True and out["version"] == "abc1234"
