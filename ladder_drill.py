#!/usr/bin/env python3
"""
Ladder drill: replays synthetic outages through the NEW ladder and prints what it would do, minute by minute.
No network, no SSH, no power actions: it only calls the pure decision function. Run on the Watchdog Pi:

    python3 ladder_drill.py              # all scenarios
    python3 ladder_drill.py storage      # one scenario (name prefix)
"""
import sys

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


def main(argv: list[str]) -> int:
    want = argv[0].lower() if argv else ""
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
