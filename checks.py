"""
Health check functions. Each returns (bool, str) — (is_healthy, detail).
"""

import urllib3
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)


import json
import os
import subprocess
import time
from datetime import datetime, UTC
import requests
import transport
from config import (
    INTERNET_CHECK_HOST,
    ROUTER_HOST,
    PUBLIC_PING_HOST,
    TRAVELNET_API_URL,
    WATCHDOG_TOKEN,
    TRAVELNET_TAILSCALE_HOST,
    TRAVELNET_LAN_HOST,
    TRAVELNET_API_URL_LAN,
    PREFECT_API_URL,
    PREFECT_API_AUTH_STRING,
    TRAVELNET_SSH_USER,
    PREFECT_WORKER_CONTAINER,
    SHELLY_IP,
    CERT_CHECK_PATHS,
    CERT_WARN_DAYS,
    CERT_CRITICAL_DAYS,
)


def check_internet() -> tuple[bool, str]:
    """Ping 8.8.8.8 to confirm internet connectivity."""
    result = subprocess.run(
        ["ping", "-c", "2", "-W", "3", INTERNET_CHECK_HOST],
        capture_output=True,
    )
    ok = result.returncode == 0
    return ok, "ok" if ok else "no response from 8.8.8.8"


def check_router_and_public() -> tuple[bool, bool]:
    """(router answers, 1.1.1.1 answers): the pair that tells an upstream outage from a router one. Observe-only."""
    from connlog import default_gateway, ping_ok
    return ping_ok(ROUTER_HOST or default_gateway()), ping_ok(PUBLIC_PING_HOST)


def check_shelly() -> tuple[bool, str]:
    """Check if the Shelly plug is reachable via its local API."""
    try:
        resp = requests.post(
            f"http://{SHELLY_IP}/rpc/Switch.GetStatus",
            json={"id": 0},
            timeout=5,
        )
        ok = resp.status_code == 200
        return ok, "ok" if ok else f"status {resp.status_code}"
    except requests.exceptions.ConnectionError:
        return False, "unreachable"
    except requests.exceptions.Timeout:
        return False, "timed out"
    except Exception as e:
        return False, str(e)

TAILSCALE_RESTART_MIN_INTERVAL_S = 3600   # never restart the local daemon more than once an hour
_last_tailscale_restart = float("-inf")


def _local_tailscaled_healthy() -> bool:
    """True when the LOCAL tailscaled reports BackendState 'Running'. Any error counts as unhealthy."""
    try:
        result = subprocess.run(["tailscale", "status", "--json"], capture_output=True, text=True, timeout=10)
        return json.loads(result.stdout).get("BackendState") == "Running"
    except Exception:
        return False


def check_tailscale_ping() -> tuple[bool, str]:
    """Ping TravelNet Pi via Tailscale to confirm it is reachable.

    A failed ping usually means TravelNet is down, not that this Pi's tailscaled is broken, so the local
    daemon is restarted only when it is itself unhealthy, and at most once an hour.
    """
    global _last_tailscale_restart
    ok, detail = _do_tailscale_ping()
    if ok:
        return ok, detail
    if _local_tailscaled_healthy() or time.monotonic() - _last_tailscale_restart < TAILSCALE_RESTART_MIN_INTERVAL_S:
        return ok, detail
    _last_tailscale_restart = time.monotonic()
    try:
        subprocess.run(["sudo", "systemctl", "restart", "tailscaled"], timeout=30, capture_output=True)
    except subprocess.TimeoutExpired:
        pass
    time.sleep(15)
    return _do_tailscale_ping()  # authoritative result

def _do_tailscale_ping() -> tuple[bool, str]:
    result = subprocess.run(
        ["ping", "-c", "2", "-W", "3", TRAVELNET_TAILSCALE_HOST],
        capture_output=True,
    )
    ok = result.returncode == 0
    return ok, "ok" if ok else f"no ping response from {TRAVELNET_TAILSCALE_HOST}"


def check_lan_ping() -> tuple[bool, str]:
    """Ping the TravelNet Pi's LAN IP to confirm it is reachable. This is the
    primary reachability signal feeding travelnet_healthy — check_tailscale_ping()
    is now monitor-only and no longer load-bearing for the recovery ladder."""
    result = subprocess.run(
        ["ping", "-c", "2", "-W", "3", TRAVELNET_LAN_HOST],
        capture_output=True,
    )
    ok = result.returncode == 0
    return ok, "ok" if ok else f"no ping response from {TRAVELNET_LAN_HOST}"


def check_api() -> tuple[bool, str]:
    """Hit the TravelNet API health endpoint directly on the FastAPI container
    over the LAN (port 8000, plain HTTP — no nginx/TLS in front, so there is
    no certificate to verify for this check)."""
    try:
        resp = requests.get(
            f"{TRAVELNET_API_URL_LAN}/metadata/watchdog",
            headers={"Authorization": f"Bearer {WATCHDOG_TOKEN}"},
            timeout=10,
        )
        ok = resp.status_code == 200
        return ok, f"status {resp.status_code}"
    except requests.exceptions.ConnectionError:
        return False, "connection refused"
    except requests.exceptions.Timeout:
        return False, "timed out"
    except Exception as e:
        return False, str(e)

def _check_public_path() -> tuple[bool, str]:
    """Hit the TravelNet API health endpoint via the Cloudflare tunnel (api.travelnet.dev).
    Uses standard chain-of-trust verification (verify=True), not CERT_PATH pinning —
    this call goes through Cloudflare's edge, which presents its own managed cert
    (not our origin's), so pinning to our own cert would fail on every healthy
    check. This check is about confirming the public path is reachable at all,
    which the public CA trust store is the right tool for."""
    try:
        resp = requests.get(
                f"{TRAVELNET_API_URL}/metadata/status",  # open route: no token sent over the internet
                timeout=10,
                verify=True,
            )
        ok = resp.status_code == 200
        return ok, f"status {resp.status_code}"
    except requests.exceptions.ConnectionError:
        return False, "connection refused"
    except requests.exceptions.Timeout:
        return False, "timed out"
    except Exception as e:
        return False, str(e)


def _cloudflare_edge_reachable() -> bool:
    """Read-only probe of Cloudflare itself (not our tunnel): a 200 from the edge counts."""
    try:
        return requests.get("https://www.cloudflare.com/cdn-cgi/trace", timeout=5, verify=True).status_code == 200
    except Exception:
        return False


def check_cloudflare() -> tuple[bool, str]:
    """Public path check, with a diagnosis on failure: Cloudflare itself down, or our tunnel/origin behind it?
    The caller only alerts when the TravelNet Pi is healthy locally, so a reachable edge points at the tunnel."""
    ok, detail = _check_public_path()
    if ok:
        return ok, detail
    if _cloudflare_edge_reachable():
        return False, f"{detail}; Cloudflare edge reachable, so the tunnel/cloudflared is the likely fault"
    return False, f"{detail}; Cloudflare edge also unreachable, so Cloudflare or this Pi's internet is down"


def check_ssh() -> tuple[bool, bool, str]:
    """
    Check SSH reachability of the TravelNet Pi via both Tailscale and LAN.
    Both paths are attempted every cycle so lan_ok always reflects a real
    result rather than "not attempted". Tailscale remains the preferred path
    for detail-message ordering and for anything downstream that reads
    tailscale_ok first (e.g. ssh_ok = tailscale_ok or lan_ok).
    Returns (tailscale_ok, lan_ok, detail).
    """
    ssh_cmd = [
        "ssh", "-i", transport.ssh_key(),
        "-o", "ConnectTimeout=5",
        "-o", "StrictHostKeyChecking=no",
        "-o", "BatchMode=yes",
    ]

    def _try(host: str) -> bool:
        try:
            result = subprocess.run(
                ssh_cmd + [f"{TRAVELNET_SSH_USER}@{host}", "ping" if transport.using_gate() else "echo ok"],
                capture_output=True,
                timeout=15,
            )
            return result.returncode == 0 and result.stdout.decode().strip() == "ok"
        except Exception:
            return False

    tailscale_ok = _try(TRAVELNET_TAILSCALE_HOST)
    lan_ok = _try(TRAVELNET_LAN_HOST)

    if tailscale_ok and lan_ok:
        detail = "tailscale ok, lan ok"
    elif tailscale_ok:
        detail = "tailscale ok, lan failed"
    elif lan_ok:
        detail = "tailscale failed, lan ok"
    else:
        detail = "both failed"

    return tailscale_ok, lan_ok, detail


def check_prefect_server() -> tuple[bool, str]:
    """Check Prefect server is up via its health endpoint."""
    try:
        resp = requests.get(f"{PREFECT_API_URL}/health", timeout=10)
        ok = resp.status_code == 200
        return ok, "ok" if ok else f"status {resp.status_code}"
    except requests.exceptions.ConnectionError:
        return False, "connection refused"
    except requests.exceptions.Timeout:
        return False, "timed out"
    except Exception as e:
        return False, str(e)


def check_prefect_serve() -> tuple[bool, str]:
    """
    Check the deployments.py serve() process is running inside the container.
    With Prefect serve() there is no worker — deployments.py IS the scheduler.
    If this process is dead, no scheduled flows will run.
    """
    remote = ("check-prefect-serve" if transport.using_gate() else
              f"docker exec {PREFECT_WORKER_CONTAINER} "
              "cat /proc/1/cmdline | tr '\\0' ' ' | grep -q 'deployments' "
              "&& echo ok || echo dead")
    try:
        result = subprocess.run(
            [
                "ssh", "-i", transport.ssh_key(),
                "-o", "ConnectTimeout=10", "-o", "StrictHostKeyChecking=no", "-o", "BatchMode=yes",
                f"{TRAVELNET_SSH_USER}@{TRAVELNET_LAN_HOST}",
                remote,
            ],
            capture_output=True,
            timeout=30,
        )
    except subprocess.TimeoutExpired:
        return False, "SSH command timed out"
    if result.returncode != 0:
        return False, f"SSH failed: {result.stderr.decode().strip()}"
    output = result.stdout.decode().strip()
    return output == "ok", output


def _prefect_auth() -> tuple[str, str] | None:
    """Split PREFECT_API_AUTH_STRING on the first ':' into (user, password).
    Returns None if unset or malformed (no colon)."""
    if not PREFECT_API_AUTH_STRING or ":" not in PREFECT_API_AUTH_STRING:
        return None
    user, password = PREFECT_API_AUTH_STRING.split(":", 1)
    return user, password


FLOW_WINDOW_HOURS = 25
FLOW_SAMPLE = 50              # most recent finished runs looked at
FLOW_FAILING_RATIO = 0.8      # this share of a big enough sample failing means "flows are failing"
FLOW_FAILING_MIN_RUNS = 10


def evaluate_flow_runs(runs: list[dict]) -> tuple[bool, str]:
    """Healthy needs at least one COMPLETED run; a sample that is almost all FAILED/CRASHED is not healthy."""
    if not runs:
        return False, f"no finished flow runs in the last {FLOW_WINDOW_HOURS} hours"
    types = [(r.get("state_type") or str(r.get("state_name", "")).upper()) for r in runs]
    completed = sum(t == "COMPLETED" for t in types)
    bad = sum(t in ("FAILED", "CRASHED") for t in types)
    summary = f"{completed} completed, {bad} failed/crashed in the last {FLOW_WINDOW_HOURS}h"
    if completed == 0:
        return False, f"no COMPLETED flow run ({summary})"
    if len(runs) >= FLOW_FAILING_MIN_RUNS and bad / len(runs) >= FLOW_FAILING_RATIO:
        return False, f"most recent flow runs are failing ({summary})"
    return True, summary


def check_prefect_recent_flow() -> tuple[bool, str]:
    """
    Check that scheduled flows are actually succeeding: at least one COMPLETED run in the last 25 hours,
    and not a sample that is almost entirely FAILED/CRASHED. (A FAILED run used to count as healthy.)
    """
    from datetime import timedelta
    cutoff = (datetime.now(UTC) - timedelta(hours=FLOW_WINDOW_HOURS)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    try:
        resp = requests.post(
            f"{PREFECT_API_URL}/flow_runs/filter",
            json={
                "flow_runs": {
                    "state": {"type": {"any_": ["COMPLETED", "FAILED", "CRASHED"]}},
                    "start_time": {"after_": cutoff},
                },
                "limit": FLOW_SAMPLE,
                "sort": "START_TIME_DESC",
            },
            auth=_prefect_auth(),
            timeout=10,
        )
        if resp.status_code != 200:
            return False, f"flow_runs endpoint status {resp.status_code}"
        return evaluate_flow_runs(resp.json())
    except requests.exceptions.ConnectionError:
        return False, "connection refused"
    except requests.exceptions.Timeout:
        return False, "timed out"
    except Exception as e:
        return False, str(e)


def _parse_cert_expiry(path: str) -> tuple[int | None, str | None]:
    """Parse a PEM cert and return (days_remaining, expiry_date_iso) or (None, None) on error."""
    try:
        result = subprocess.run(
            ["openssl", "x509", "-in", path, "-noout", "-enddate"],
            capture_output=True, text=True, timeout=10,
        )
        if result.returncode != 0:
            return None, None
        # output: "notAfter=Jul 29 14:42:54 2026 GMT"
        date_str = result.stdout.strip().split("=", 1)[1].strip()
        expiry = datetime.strptime(date_str, "%b %d %H:%M:%S %Y %Z").replace(tzinfo=UTC)
        days = (expiry - datetime.now(UTC)).days
        return days, expiry.strftime("%Y-%m-%d")
    except Exception:
        return None, None


def _cert_status(days_remaining: int | None) -> str:
    if days_remaining is None:
        return "error"
    if days_remaining <= 0:
        return "expired"
    if days_remaining <= CERT_CRITICAL_DAYS:
        return "critical"
    if days_remaining <= CERT_WARN_DAYS:
        return "warn"
    return "ok"


def check_cert_expiry() -> list[dict]:
    """
    Read monitored TLS cert files from local disk copies synced by the TravelNet Pi's
    scp cron. Returns one dict per cert:
      name: str           — display name
      path: str           — file path checked
      days_remaining: int | None
      expiry_date: str | None  — "YYYY-MM-DD"
      status: "ok" | "warn" | "critical" | "expired" | "missing" | "error"
    """
    results = []
    for name, path in CERT_CHECK_PATHS:
        if not os.path.exists(path):
            results.append({
                "name": name, "path": path,
                "days_remaining": None, "expiry_date": None,
                "status": "missing",
            })
            continue
        days, expiry_date = _parse_cert_expiry(path)
        results.append({
            "name": name, "path": path,
            "days_remaining": days, "expiry_date": expiry_date,
            "status": _cert_status(days),
        })
    return results