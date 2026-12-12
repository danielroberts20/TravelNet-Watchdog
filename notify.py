"""
Pushcut notification helpers.
"""

import requests
from config import PUSHCUT_WEBHOOK_URL


def notify_with_actions(title: str, body: str, actions: list[dict]) -> None:
    """A push with action buttons (Pushcut JSON: name, url, urlBackgroundOptions, keepNotification). Never raises.
    The action URLs can carry a one-time secret, so they are never logged or printed."""
    if not PUSHCUT_WEBHOOK_URL:
        print(f"[notify] no webhook configured — would have sent: {title}: {body} (with {len(actions)} button(s))")
        return
    try:
        requests.post(PUSHCUT_WEBHOOK_URL, json={"title": title, "text": body, "actions": actions}, timeout=10)
    except Exception as e:
        print(f"[notify] failed to send notification: {type(e).__name__}")


def notify(title: str, body: str) -> None:
    """Fire a Pushcut notification. Fails silently — never block the watchdog loop."""
    if not PUSHCUT_WEBHOOK_URL:
        print(f"[notify] no webhook configured — would have sent: {title}: {body}")
        return
    try:
        requests.post(
            PUSHCUT_WEBHOOK_URL,
            json={"title": title, "text": body},
            timeout=10,
        )
    except Exception as e:
        print(f"[notify] failed to send notification: {e}")
