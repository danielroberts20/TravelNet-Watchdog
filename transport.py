"""
Which SSH key and command style the Watchdog uses to reach the main Pi (see SSH_TRANSPORT in config.py).
Read at call time so tests and a restart-free config reload behave.
"""
import config

LEGACY_KEY = "/home/dan/.ssh/watchdog_id"


def using_gate() -> bool:
    return config.SSH_TRANSPORT == "gate"


def ssh_key() -> str:
    return config.GATE_SSH_KEY if using_gate() else LEGACY_KEY
