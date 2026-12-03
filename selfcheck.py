"""
Checks on the Watchdog Pi itself. It has had power problems (under-voltage), an SD card and no RTC, so a sick
Watchdog must say so instead of silently monitoring badly. Pure decoding/evaluation; the I/O wrappers are thin.
"""
import shutil
import subprocess

from alerting import Issue

DAY = 24 * 3600
MIN_FREE_BYTES = 500 * 1024 * 1024
MIN_FREE_FRACTION = 0.10
MAX_CLOCK_SKEW_S = 120


def decode_throttled(value: int) -> dict:
    """Bits of `vcgencmd get_throttled` (Raspberry Pi firmware documentation)."""
    return {
        "undervoltage_now": bool(value & 0x1), "freq_capped_now": bool(value & 0x2),
        "throttled_now": bool(value & 0x4), "temp_limit_now": bool(value & 0x8),
        "undervoltage_occurred": bool(value & 0x10000), "throttled_occurred": bool(value & 0x40000),
    }


def read_throttled(run=subprocess.run) -> int | None:
    try:
        out = run(["vcgencmd", "get_throttled"], capture_output=True, text=True, timeout=5).stdout
        return int(out.strip().split("=")[1], 16)
    except Exception:
        return None


def read_disk(path: str = "/") -> tuple[int, int] | None:
    try:
        u = shutil.disk_usage(path)
        return u.free, u.total
    except OSError:
        return None


def evaluate_self(throttled: int | None, disk: tuple[int, int] | None) -> list[Issue]:
    issues: list[Issue] = []
    if throttled is not None:
        t = decode_throttled(throttled)
        # ONE issue key whatever the flags say: an unstable supply flips between "now" and "since boot" every few
        # minutes, and two keys meant a "resolved" plus a new alert on every flip. The text may change silently;
        # reminders are daily and there is no "resolved" push (the history flag only clears at the next reboot).
        if t["undervoltage_now"] or t["throttled_now"]:
            text = f"under-voltage/throttled right now (flags {throttled:#x}); check its power supply"
        elif t["undervoltage_occurred"]:
            text = f"under-voltage occurred since boot (flags {throttled:#x}); check its power supply"
        else:
            text = ""
        if text:
            issues.append(Issue("self_power", "warn", "Watchdog Pi power", text, remind_s=DAY,
                                announce_resolved=False))
    if disk is not None:
        free, total = disk
        if free < MIN_FREE_BYTES or (total and free / total < MIN_FREE_FRACTION):
            issues.append(Issue("self_disk", "critical", "Watchdog Pi disk",
                                f"only {free // (1024 * 1024)} MB free on its SD card; logs and state may fail to save"))
    return issues


def clock_skew_issue(skew_seconds: float | None) -> list[Issue]:
    """The Watchdog Pi has no RTC: a wrong clock breaks cooldowns and cert-expiry maths."""
    if skew_seconds is not None and abs(skew_seconds) > MAX_CLOCK_SKEW_S:
        return [Issue("self_clock", "warn", "Watchdog Pi clock",
                      f"clock differs from the TravelNet Pi by {abs(skew_seconds):.0f} s", remind_s=DAY)]
    return []
