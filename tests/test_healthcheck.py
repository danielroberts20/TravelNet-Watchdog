"""Healthchecks.io dead-man's-switch ping: off without a URL, bounded, never leaks the URL."""
import logging
import os
import sys
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import healthcheck

URL = "https://hc-ping.com/SECRET-UUID-1234"


def test_no_url_means_no_request():
    with mock.patch.object(healthcheck.requests, "get") as get:
        assert healthcheck.ping("") is False
        assert healthcheck.ping(None) is False
    get.assert_not_called()


def test_ping_sends_one_get_with_a_timeout():
    with mock.patch.object(healthcheck.requests, "get") as get:
        assert healthcheck.ping(URL) is True
    get.assert_called_once_with(URL, timeout=healthcheck.PING_TIMEOUT_S)


def test_failure_never_raises_and_never_logs_the_url(caplog):
    err = healthcheck.requests.exceptions.ConnectionError(f"Max retries exceeded with url: {URL}")
    with mock.patch.object(healthcheck.requests, "get", side_effect=err), caplog.at_level(logging.DEBUG):
        assert healthcheck.ping(URL) is False
    assert "ConnectionError" in caplog.text
    assert "SECRET-UUID" not in caplog.text


def test_http_error_status_counts_as_failure(caplog):
    resp = mock.Mock()
    resp.raise_for_status.side_effect = healthcheck.requests.exceptions.HTTPError(f"404 for url: {URL}")
    with mock.patch.object(healthcheck.requests, "get", return_value=resp), caplog.at_level(logging.DEBUG):
        assert healthcheck.ping(URL) is False
    assert "SECRET-UUID" not in caplog.text


def test_watchdog_loop_pings_after_the_heartbeat():
    import inspect
    import watchdog
    src = inspect.getsource(watchdog.run)
    assert src.index("push_heartbeat(") < src.index("healthcheck.ping(WATCHDOG_HEALTHCHECK_IO_PING_URL)") < src.index("time.sleep(CHECK_INTERVAL_SECONDS)")
