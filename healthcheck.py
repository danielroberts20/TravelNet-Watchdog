"""
Dead-man's-switch ping to Healthchecks.io.

Each Watchdog cycle that completes sends one GET. If the pings stop (power cut, home internet down, this Pi dead),
Healthchecks.io alerts through its own channels (email/Telegram), which do not depend on anything at home.

The ping URL is a secret: it is never logged, and only the exception type is.
"""
import logging

import requests

log = logging.getLogger(__name__)

PING_TIMEOUT_S = 10


def ping(url: str | None) -> bool:
    """Send one ping. Returns True on success; does nothing (False) when no URL is configured. Never raises."""
    if not url:
        return False
    try:
        requests.get(url, timeout=PING_TIMEOUT_S).raise_for_status()
        return True
    except Exception as e:
        log.warning("Healthchecks ping failed: %s", type(e).__name__)
        return False
