"""
Network watch: Tailscale and DNS as first-class, alerting signals.

Until now the Tailscale ping only appeared on the status page and in the heartbeat, and nothing watched DNS. Those two
are how the owner reaches the main Pi from abroad (the Cloudflare tunnel is the other way, and already has its own
alert), so a silent failure is a trap. This turns them into issues with confirmation, daily reminders and a "resolved"
notice, through the same alert manager as the host issues.

It only OBSERVES and alerts. Tailscale's recovery (restarting the local daemon, at most hourly) stays where it was.

Rules that keep it quiet:
  * Tailscale is judged only while the internet and the LAN path are fine. If the LAN is down the whole host is down
    and the recovery ladder owns that; a Tailscale failure is then a symptom, not news.
  * DNS is judged only while the internet is up.
  * A cycle in which a signal cannot be judged leaves its counter alone (an open alert stays open, a building one
    neither resets nor grows); only a judged-healthy cycle clears it.
All I/O is injected, so this is unit-tested without a network.
"""
import socket
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout

from alerting import Issue

DAY = 24 * 3600
NET_PREFIX = "net_"

# `dns_pin` temporarily swaps `socket.getaddrinfo` for the heartbeat; keep the genuine resolver from import time so
# a check can never "succeed" by hitting that pin.
_REAL_GETADDRINFO = socket.getaddrinfo


def check_dns(host: str, resolve=_REAL_GETADDRINFO, timeout: float = 5.0) -> tuple[bool, str]:
    """Resolve `host` with the system resolver, giving up after `timeout` seconds."""
    if not host:
        return True, "no host configured"
    pool = ThreadPoolExecutor(max_workers=1)
    try:
        answers = pool.submit(resolve, host, 443).result(timeout=timeout)
        return (True, f"{len(answers)} address(es)") if answers else (False, "no addresses")
    except FutureTimeout:
        return False, f"timed out after {timeout:.0f} s"
    except OSError as e:
        return False, type(e).__name__
    except Exception as e:
        return False, type(e).__name__
    finally:
        pool.shutdown(wait=False)


class NetWatch:
    def __init__(self, tailscale_cycles: int = 5, dns_cycles: int = 3):
        self._limit = {"net_tailscale": tailscale_cycles, "net_dns": dns_cycles}
        self._fails = {k: 0 for k in self._limit}

    def prime(self, keys) -> None:
        """After a restart, treat already-announced issues as confirmed so they are not resolved and re-announced."""
        for key in keys:
            if key in self._limit:
                self._fails[key] = self._limit[key]

    def update(self, internet_ok: bool, lan_ok: bool, tailscale_ok: bool | None, dns_ok: bool | None) -> list[Issue]:
        if internet_ok and lan_ok and tailscale_ok is not None:
            self._fails["net_tailscale"] = 0 if tailscale_ok else self._fails["net_tailscale"] + 1
        if internet_ok and dns_ok is not None:
            self._fails["net_dns"] = 0 if dns_ok else self._fails["net_dns"] + 1
        issues: list[Issue] = []
        if self._fails["net_tailscale"] >= self._limit["net_tailscale"]:
            issues.append(Issue("net_tailscale", "warn", "Tailscale",
                                "TravelNet is not answering over Tailscale although the LAN path is fine; remote "
                                "access through the tailnet may be broken (the Cloudflare route is separate)",
                                remind_s=DAY))
        if self._fails["net_dns"] >= self._limit["net_dns"]:
            issues.append(Issue("net_dns", "warn", "DNS",
                                "the public API hostname does not resolve from the Watchdog Pi while the internet "
                                "is up; check the router's DNS and the Cloudflare zone", remind_s=DAY))
        return issues
