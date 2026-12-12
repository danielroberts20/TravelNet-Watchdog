#!/usr/bin/env python3
"""
Ladder drill: replays synthetic outages through the NEW ladder and prints what it would do, minute by minute.
No network, no SSH, no power actions: it only calls the pure decision function. Run on the Watchdog Pi:

    python3 ladder_drill.py              # all scenarios
    python3 ladder_drill.py storage      # one scenario (name prefix)
"""
import sys

import container_recovery
import ladder
from ladder import HostView, LadderConfig

CFG = LadderConfig(cooldown_seconds=300, internet_fail_threshold=2, api_fail_threshold=2, ssh_fail_threshold=2)

SCENARIOS = {
    "hung-api (host fine)":        HostView(True, False, False),
    "storage trouble":             HostView(True, True, False),
    "overloaded host":             HostView(True, False, True),
    "no host report (stale/hung)": HostView(False, False, False),
}


def replay(host: HostView, minutes: int = 45) -> list[str]:
    lines, last_at, last_action, hold_since, hold_cycles = [], 0.0, None, None, 0
    now = 1_000_000.0
    for m in range(1, minutes + 1):
        now += 60
        d = ladder.decide_v2(m, now, last_at, last_action, True, False, True, 0, host, hold_since, CFG,
                             rung_failures=m - hold_cycles)
        if d.hold:
            hold_cycles += 1
            hold_since = hold_since or now
        if d.action != ladder.NONE:
            last_at, last_action = now, d.action
            lines.append(f"  minute {m:>2}: {d.action}")
        elif d.hold and (hold_cycles == 1):
            lines.append(f"  minute {m:>2}: HOLD (host overloaded) up to {CFG.overload_hold_seconds // 60} min")
        elif d.veto and not any("WITHHELD" in l for l in lines):
            lines.append(f"  minute {m:>2}: WITHHELD power cycle ({d.veto}); owner alerted, manual decision")
    return lines or ["  (nothing)"]


CONTAINER_SCENARIOS = {
    "container: trevor down, host fine":        dict(),
    "container: host overloaded":               dict(overloaded=True),
    "container: storage trouble":               dict(storage_trouble=True),
    "container: TravelNet down too (ladder)":   dict(healthy=False),
    "container: restarts never help":           dict(stays_down=True),
    "container: Docker brings it back at 10 m": dict(back_at=10),
}


def replay_container(minutes: int = 120, healthy=True, overloaded=False, storage_trouble=False, stays_down=False,
                     back_at: int | None = None) -> list[str]:
    """One container down from minute 1, probed every 5 minutes. A real restart brings it back unless `stays_down`."""
    cr = container_recovery.ContainerRecovery(["trevor"])
    now, lines, up, noted_hold = 1_000_000.0, [], False, False
    for m in range(1, minutes + 1):
        now += 60
        if back_at is not None and m >= back_at:
            up = True
        if m % 5 == 0 or m == 1:
            view = {"known": True, "probed_at": now, "polled_at": now, "running": ["trevor"] if up else []}
        for v in cr.evaluate(now, view, healthy, False, overloaded, storage_trouble):
            if v.action == container_recovery.RESTART:
                cr.record("trevor", now)
                lines.append(f"  minute {m:>3}: restart trevor ({v.why})")
                up = not stays_down
            elif v.exhausted and not any("BUDGET" in l for l in lines):
                lines.append(f"  minute {m:>3}: BUDGET SPENT ({v.why}); owner alerted, no more automatic restarts")
            elif v.why.startswith(("TravelNet", "host", "storage")) and not noted_hold:
                noted_hold = True
                lines.append(f"  minute {m:>3}: WITHHELD ({v.why})")
    return lines or ["  (nothing: Docker or the host monitor got there first, or nothing was needed)"]


def main(argv: list[str]) -> int:
    want = argv[0].lower() if argv else ""
    for name, kw in CONTAINER_SCENARIOS.items():
        if want and not name.lower().startswith(want):
            continue
        print(f"\n{name}")
        print("\n".join(replay_container(**kw)))
    if want.startswith("container"):
        return 0
    print("Replays the new ladder only. The loop additionally caps automatic power cycles at 2 per outage,\n"
          "so repeated power_cycle lines below would not all happen.")
    for name, host in SCENARIOS.items():
        if want and not name.lower().startswith(want):
            continue
        print(f"\n{name}: API down from minute 1")
        print("\n".join(replay(host)))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
