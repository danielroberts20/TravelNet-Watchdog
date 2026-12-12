@CONTEXT.md

# CLAUDE.md — Watchdog (public-safe)

The line above loads this repository's `CONTEXT.md` automatically: working agreements, production safety, privacy and the
docs rule. The rules below are specific to the Watchdog. This is a public repository: never put secrets, addresses or
private hostnames in it.

## What this is
A daemon on a **separate Raspberry Pi** that watches the TravelNet server and can recover it: restart containers, reboot it
gracefully, and **cut and restore its mains power through a smart plug**. Treat every change as one that could cut power to a
production database.

## Hard rules
1. **Never trigger a real action while developing:** not the plug, not a reboot, not a container restart, not the manual
   action routes. Use the fakes in `tests/`, `ladder_drill.py` (replays outages and touches nothing) and mocked transports.
2. **`ACTION_MODE` (shadow or live) and `SSH_TRANSPORT` (legacy or gate) are the owner's decision.** Do not change them, edit
   `.env`, or print tokens and secrets.
3. **Never start a second instance** (`python watchdog.py`) on the Pi: two loops would both act. Deploy is `git pull`, run the
   tests, `sudo systemctl restart watchdog`, then read the log.
4. **Do not weaken the safety rules:** automatic power cycles are capped per outage; a stale, missing or unknown host report
   never holds or vetoes recovery; the storage veto and the overload hold stay in the new ladder. Any new automatic behaviour
   ships in shadow first, with a scenario in `ladder_drill.py` and loop-level tests.
5. **Pin side effects in tests**, not just decisions: pushes, saved state flags, log lines. A refactor once silently deleted the
   outage alert because only decisions were pinned.
6. **The loop must survive.** Checks, the observer and the alerting must never raise into the main loop.
7. **Time:** the Pi has no real-time clock, so the date can be wrong for a while after boot. Do not trust the wall clock at
   start-up.
8. **Tests:** `.venv/bin/python -m pytest -q tests/`, at low priority (`nice -n 19`). They make no network calls and run no
   actions. Never run heavy installs on the Pi.
   `tests/conftest.py` pins live mode, the gate, URLs and tokens to safe test values and refuses real `ssh`/`sudo`/`docker` and non-local network calls (2026-12-12: before that, tests run in the live folder read its real `.env` and rebooted the production Pi). Do not weaken it, and when a test needs a real-looking setting, set it inside the test.
9. **Docs:** this service's documentation is the Watchdog section of the private docs repo (overview, architecture,
   decisions, limitations, glossary, history, and `reference/` checks, actions, config, endpoints, failure modes, plus the
   operations guide and the triage page for any new push). That repo may not be on the machine you are using: if so, say so,
   list the pages that need changing, and hand the list over. The work is not done until the docs PR exists.
10. **Working style:** explain and wait for "go"; wait for "commit and open PR" and for "merge"; check CI before merging (this
    repo has none, so run the tests and say what you ran).
