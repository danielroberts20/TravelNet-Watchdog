"""The Watchdog sends TravelNet its heartbeat token on the two status reads and no token to the open status route.

TravelNet accepts only WATCHDOG_TOKEN (or the Dashboard's owner token) on /metadata/watchdog and /metadata/readiness;
the old shared upload token is gone from the Watchdog (TravelNet docs plans/NARROW_TOKENS.md).
"""
from unittest.mock import MagicMock, patch

import checks
import config
import datawatch
import host_monitor


class _Get:
    def __init__(self):
        self.calls = []

    def __call__(self, url, **kwargs):
        self.calls.append((url, kwargs.get("headers")))
        r = MagicMock(status_code=200)
        r.json.return_value = {}
        return r


def test_the_old_upload_token_is_not_read_any_more():
    assert not hasattr(config, "TRAVELNET_API_TOKEN")


def test_api_check_sends_the_watchdog_token():
    get = _Get()
    with patch.object(checks.requests, "get", get):
        checks.check_api()
    (url, headers), = get.calls
    assert url.endswith("/metadata/watchdog")
    assert headers == {"Authorization": f"Bearer {config.WATCHDOG_TOKEN}"}


def test_readiness_read_sends_the_watchdog_token():
    get = _Get()
    host_monitor.fetch_via_api(get=get)
    (url, headers), = get.calls
    assert url.endswith("/metadata/readiness")
    assert headers == {"Authorization": f"Bearer {config.WATCHDOG_TOKEN}"}


def test_open_status_route_gets_no_token():
    get = _Get()
    datawatch.fetch_status(get=get)
    with patch.object(checks.requests, "get", get):
        checks.check_cloudflare()
    assert [u.rsplit("/", 2)[-2:] for u, _ in get.calls] == [["metadata", "status"]] * 2
    assert all(h is None for _, h in get.calls)
