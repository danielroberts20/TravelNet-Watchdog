"""Keep every test off the network: the observer's default data poll and DNS check are replaced for all tests."""
import pytest

import observer


@pytest.fixture(autouse=True)
def _no_network_in_observer_defaults(monkeypatch):
    monkeypatch.setattr(observer, "_DEFAULT_FETCH_DATA", lambda: None)
    monkeypatch.setattr(observer, "_DEFAULT_CHECK_DNS", lambda host: (True, "stub"))
