"""
Data-gap watch: an independent second opinion on whether data is still arriving.

TravelNet's own flows alert on stale data, but they run on the very host that can break. This reads the API's open
`/metadata/status` route (the last upload time per stream) from outside and raises a warning when a stream has been
quiet for longer than its limit. It only OBSERVES and alerts: nothing here restarts, reboots or power-cycles anything.

Design points:
  * Ages are measured against the server's own `generated_at`, never the Watchdog Pi's clock (no RTC: after a
    boot its date can be months wrong until NTP steps it).
  * A stream with no data at all (`None`) is not flagged: that is "never started", not "stopped".
  * Limits are deliberately generous and warn-only. A flight, a switched-off phone or a quiet week of spending is
    normal on a trip; the alert is a prompt to look, repeated daily, with a "resolved" notice when data returns.
  * `fetch_status()` returns None when the API cannot be read; the observer then changes nothing (it neither raises
    nor resolves), because the recovery ladder owns the "API is down" situation.
All I/O is injected, so this is unit-tested without a network.
"""
from datetime import datetime, timedelta, timezone

import requests

from alerting import Issue
from config import TRAVELNET_API_TOKEN, TRAVELNET_API_URL_LAN

DAY = 24 * 3600

# stream key in `/metadata/status` -> label used in the alert text
STREAM_LABELS = {
    "location_overland": "GPS (Overland)",
    "location_shortcuts": "location (Shortcuts)",
    "health": "health",
    "workouts": "workouts",
    "transactions": "transactions",
    "fx_rates": "exchange rates",
}


def fetch_status(get=requests.get) -> dict | None:
    try:
        r = get(f"{TRAVELNET_API_URL_LAN}/metadata/status",
                headers={"Authorization": f"Bearer {TRAVELNET_API_TOKEN}"}, timeout=8)
        r.raise_for_status()
        data = r.json()
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _parse(value) -> datetime | None:
    """A timestamp (`2026-12-12T03:55:00Z`) or a bare date (`2026-12-09`) as an aware UTC datetime, else None."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip().replace("Z", "+00:00")
    if text.endswith(" UTC"):
        text = text[:-4]
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def stream_ages(status: dict) -> dict[str, float | None]:
    """Seconds since each known stream last received data, measured against the server's own clock.
    {} if the payload has no readable `generated_at` or `last_upload`; None for a stream with no (readable) data."""
    server_now = _parse(status.get("generated_at"))
    last = status.get("last_upload")
    if server_now is None or not isinstance(last, dict):
        return {}
    ages: dict[str, float | None] = {}
    for key in STREAM_LABELS:
        raw = last.get(key)
        stamp = _parse(raw)
        if stamp is None:
            ages[key] = None
            continue
        if isinstance(raw, str) and len(raw.strip()) == 10:      # a bare date: data can be from anywhere in that day
            stamp += timedelta(days=1)
        ages[key] = max(0.0, (server_now - stamp).total_seconds())
    return ages


def _fmt_age(seconds: float) -> str:
    if seconds < 2 * 3600:
        return f"{int(seconds // 60)} min"
    if seconds < 3 * DAY:
        return f"{int(seconds // 3600)} h"
    return f"{int(seconds // DAY)} days"


def evaluate(status: dict, limits_hours: dict[str, float]) -> list[Issue]:
    issues: list[Issue] = []
    for key, age in stream_ages(status).items():
        limit = limits_hours.get(key)
        if age is None or limit is None or age <= limit * 3600:
            continue
        issues.append(Issue(
            f"data_gap_{key}", "warn", "Data gap",
            f"no new {STREAM_LABELS[key]} data for {_fmt_age(age)} (limit {_fmt_age(limit * 3600)}); "
            "flights and a switched-off phone are normal, otherwise check the upload path",
            remind_s=DAY))
    return issues


def summary(status: dict | None, limits_hours: dict[str, float]) -> dict:
    """What the status page may show: ages and limits per stream, or {"known": False} when unreadable."""
    ages = stream_ages(status) if status else {}
    if not ages:
        return {"known": False}
    return {"known": True, "streams": {k: {"age_s": None if a is None else int(a), "limit_h": limits_hours.get(k)}
                                       for k, a in ages.items()}}
