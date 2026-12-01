"""
Helpers for the Watchdog's log routes and the TravelNet log mirror.

* redact(): the mirror copies TravelNet's container logs onto this Pi. Those logs hold precise coordinates and photo
  filenames, so both are replaced before anything is written to disk.
* tail_lines() / tail_bytes(): read only the END of a file, so a log route never loads a whole multi-megabyte file.
"""
import os
import re

# lat/lon pairs written as "-37.85387, 145.02007" (3+ decimals each, so ordinary numbers like 1.5, 2.25 survive)
_PAIR = re.compile(r"-?\d{1,3}\.\d{3,}\s*,\s*-?\d{1,3}\.\d{3,}")
# labelled values: lat=..., latitude: ..., lon "...", longitude=...
_LABELLED = re.compile(r"(?i)\b(lat(?:itude)?|lon(?:g(?:itude)?)?|lng)\b(\W{0,4})-?\d{1,3}\.\d+")
# anything that ends in a photo/video extension, including the path in front of it
_PHOTO = re.compile(r"(?i)\S*\.(?:heic|heif|jpe?g|png|mov|mp4|dng|gif|webp)\b")


def redact(text: str) -> str:
    """Remove coordinates and photo filenames from log text; everything else is kept for debugging."""
    text = _PAIR.sub("<coords>", text)
    text = _LABELLED.sub(lambda m: f"{m.group(1)}{m.group(2)}<redacted>", text)
    return _PHOTO.sub("<photo>", text)


def tail_bytes(path: str, max_bytes: int) -> tuple[bytes, bool]:
    """The last `max_bytes` of a file and whether the file was longer. Reads only that much."""
    with open(path, "rb") as f:
        size = f.seek(0, os.SEEK_END)
        start = max(0, size - max_bytes)
        f.seek(start)
        return f.read(max_bytes), start > 0


def tail_lines(path: str, n: int, max_bytes: int = 256 * 1024) -> list[str]:
    """The last `n` lines of a file, reading backwards in blocks (never the whole file)."""
    with open(path, "rb") as f:
        end = f.seek(0, os.SEEK_END)
        block, data, pos = 8192, b"", end
        while pos > 0 and data.count(b"\n") <= n and len(data) < max_bytes:
            step = min(block, pos)
            pos -= step
            f.seek(pos)
            data = f.read(step) + data
    lines = data.decode("utf-8", errors="replace").splitlines()
    if pos > 0 and lines:
        lines = lines[1:]            # the first line is probably cut in half
    return lines[-n:]
