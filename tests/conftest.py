"""
Test isolation. READ THIS BEFORE CHANGING IT.

On the Watchdog Pi the checkout has a real `.env` (live mode, the gate key, the plug, tokens, push and off-site URLs).
`config.py` loads it at import, and python-dotenv never overrides a variable that is already set. The loop tests drive
`watchdog.run()` through simulated outages, so with the real `.env` they climbed the live ladder and called the REAL gate:
on 2026-12-12 that rebooted the production Pi (and the same run pinged the off-site check).

So, before anything imports `config`, this file pins every setting that could reach a real device or service to a safe
test value, then refuses real `ssh`/`scp`/`sudo`/`systemctl`/`docker`/`curl`/`ping` processes and any non-local network
connection. A test that really needs one of those must replace it itself (as the injected-runner tests do), and if a
mistake slips through it fails loudly instead of acting.
"""
import ipaddress
import os
import socket
import subprocess
import tempfile

_SANDBOX = tempfile.mkdtemp(prefix="watchdog-tests-")

# Forced (not setdefault): the real .env must not win. TEST-NET addresses and .invalid names never route.
_FORCED = {
    "ACTION_MODE": "shadow", "SSH_TRANSPORT": "legacy",
    "GATE_SSH_KEY": "/nonexistent/test-gate-key",
    "TRAVELNET_LAN_HOST": "192.0.2.10", "TRAVELNET_API_URL": "https://api.test.invalid",
    "TRAVELNET_API_URL_LAN": "http://192.0.2.10:8000", "TRAVELNET_TAILSCALE_HOST": "tailnet.test.invalid",
    "PREFECT_API_URL": "http://192.0.2.10:4200/api", "PREFECT_API_AUTH_STRING": "",
    "WATCHDOG_TOKEN": "test-token", "WATCHDOG_ADMIN_TOKEN": "test-admin-token",
    "SHELLY_IP": "192.0.2.11", "PC_TAILSCALE_HOST": "pc.test.invalid", "PC_MAC": "00:00:00:00:00:00",
    "PUSHCUT_WEBHOOK_URL": "", "WATCHDOG_HEALTHCHECK_IO_PING_URL": "", "ALERT_EMAIL_HC_URL": "",
    "WATCHDOG_STATE_PATH": os.path.join(_SANDBOX, "state.json"),
    "WATCHDOG_MAINTENANCE_PATH": os.path.join(_SANDBOX, "maintenance.json"),
    "WATCHDOG_INCIDENT_LOG": os.path.join(_SANDBOX, "incidents.jsonl"),
    "WATCHDOG_INCIDENT_OPEN": os.path.join(_SANDBOX, "incident_open.json"),
    "WATCHDOG_OUTAGE_LOG": os.path.join(_SANDBOX, "outages.jsonl"),
    "WATCHDOG_OUTAGE_OPEN": os.path.join(_SANDBOX, "outage_open.json"),
    "WATCHDOG_CONNLOG": os.path.join(_SANDBOX, "connectivity.jsonl"),
    "WATCHDOG_HISTORY": os.path.join(_SANDBOX, "history.jsonl"),
    "WATCHDOG_ACTION_LOG": os.path.join(_SANDBOX, "actions.jsonl"),
    "ADMIN_TAILSCALE_LOGIN": "", "ADMIN_TAILSCALE_DEVICES": "", "WATCHDOG_READ_TOKEN": "",
    "CERT_PATH": os.path.join(_SANDBOX, "cert.crt"),
}
os.environ.update(_FORCED)

import pytest  # noqa: E402

import config  # noqa: E402  (must come after the environment is pinned)

if config.ACTION_MODE != "shadow" or config.SSH_TRANSPORT != "legacy":
    pytest.exit("Refusing to run: the tests must never see live mode or the gate transport.", returncode=3)

_BLOCKED = {"ssh", "scp", "sudo", "systemctl", "docker", "curl", "ping", "wakeonlan", "reboot", "shutdown"}
_REAL_POPEN = subprocess.Popen
_REAL_CONNECT = socket.socket.connect
_REAL_CONNECT_EX = socket.socket.connect_ex


def _is_local(address) -> bool:
    if isinstance(address, (str, bytes)):          # AF_UNIX
        return True
    host = address[0] if isinstance(address, tuple) and address else ""
    if host in ("localhost", "0.0.0.0", ""):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback              # all of 127.0.0.0/8 and ::1, nothing routable
    except ValueError:
        return False


class _GuardedPopen(_REAL_POPEN):
    def __init__(self, args, *a, **k):
        first = args if isinstance(args, str) else (args[0] if args else "")
        name = os.path.basename(str(first).split()[0]) if first else ""
        if name in _BLOCKED:
            raise AssertionError(f"test tried to run a real {name!r} process: {args!r}")
        super().__init__(args, *a, **k)


def _guarded_connect(self, address):
    if not _is_local(address):
        raise AssertionError(f"test tried a real network connection to {address!r}")
    return _REAL_CONNECT(self, address)


def _guarded_connect_ex(self, address):
    if not _is_local(address):
        raise AssertionError(f"test tried a real network connection to {address!r}")
    return _REAL_CONNECT_EX(self, address)


@pytest.fixture(autouse=True)
def _isolation(monkeypatch):
    import observer
    monkeypatch.setattr(subprocess, "Popen", _GuardedPopen)
    monkeypatch.setattr(socket.socket, "connect", _guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", _guarded_connect_ex)
    # the observer's default data poll and DNS check are replaced for all tests
    monkeypatch.setattr(observer, "_DEFAULT_FETCH_DATA", lambda: None)
    monkeypatch.setattr(observer, "_DEFAULT_CHECK_DNS", lambda host: (True, "stub"))
    monkeypatch.setattr(observer, "_DEFAULT_FETCH_PROBE", lambda: None)
