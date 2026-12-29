import os
from dotenv import load_dotenv

load_dotenv()

# --- TravelNet Pi ---
TRAVELNET_TAILSCALE_HOST = os.getenv("TRAVELNET_TAILSCALE_HOST", "travelnet.tail186ff8.ts.net")
TRAVELNET_LAN_HOST = os.getenv("TRAVELNET_LAN_HOST")
# Heartbeat goes out over the LAN (see net.pin_host_to_ip in watchdog.py), but keeps
# api.travelnet.dev as the hostname/SNI so nginx presents the Let's Encrypt cert that
# CERT_PATH now verifies against — not the Tailscale-issued one.
TRAVELNET_HEARTBEAT_URL = os.getenv(
    "TRAVELNET_HEARTBEAT_URL",
    "https://api.travelnet.dev/upload/watchdog/heartbeat"
)
TRAVELNET_API_URL = os.getenv("TRAVELNET_API_URL", "https://api.travelnet.dev")
# Direct-to-container health probe (bypasses nginx entirely) — plain HTTP over the LAN.
TRAVELNET_API_URL_LAN = os.getenv("TRAVELNET_API_URL_LAN", f"http://{TRAVELNET_LAN_HOST}:8000")
PREFECT_API_URL = os.getenv("PREFECT_API_URL", f"http://{TRAVELNET_LAN_HOST}:4200/api")
PREFECT_WORKER_CONTAINER = os.getenv("PREFECT_WORKER_CONTAINER", "prefect-server")
# HTTP Basic auth for the Prefect API, format "user:password". Empty = no auth.
PREFECT_API_AUTH_STRING = os.getenv("PREFECT_API_AUTH_STRING", "")
TRAVELNET_SSH_USER = os.getenv("TRAVELNET_SSH_USER", "dan")
WATCHDOG_HEALTHCHECK_IO_PING_URL = os.getenv("WATCHDOG_HEALTHCHECK_IO_PING_URL", "")   # Healthchecks.io dead-man's switch; empty = off
# Shared with TravelNet: sent with the heartbeat, and the only token TravelNet accepts from the Watchdog on the two
# status reads (/metadata/watchdog, /metadata/readiness). The old shared upload token (TRAVELNET_API_TOKEN) is no longer
# used (TravelNet docs plans/NARROW_TOKENS.md). /metadata/status is open and is called without a token.
WATCHDOG_TOKEN = os.getenv("WATCHDOG_TOKEN", "")
# Bearer token required by this server's control routes (actions, maintenance mode) and log routes.
# Separate from WATCHDOG_TOKEN (which TravelNet also holds). Unset = those routes are refused, not open.
WATCHDOG_ADMIN_TOKEN = os.getenv("WATCHDOG_ADMIN_TOKEN", "")
# A second bearer token that can only read: the detail and log routes, never an action or maintenance mode. It is for the
# Dashboard, so the Dashboard never holds the control token. Unset (the default) = no read-only access.
WATCHDOG_READ_TOKEN = os.getenv("WATCHDOG_READ_TOKEN", "").strip()

# --- Log mirroring ---
MIRROR_INTERVAL_CYCLES = 5  # every ~5 minutes


# --- Shelly Plug ---
SHELLY_IP = os.getenv("SHELLY_IP", "192.168.0.XX")  # set after Shelly is configured
SHELLY_POWER_OFF_DELAY = 15   # seconds between off and on during power cycle

# Trust anchor for verify= calls against nginx (push_heartbeat, check_cloudflare).
# Now the api.travelnet.dev Let's Encrypt cert (renewed via certbot, independent of
# Tailscale) rather than the Tailscale-issued cert — see CERT_CHECK_PATHS below,
# which already tracks a local copy at this same path.
CERT_PATH = os.getenv("CERT_PATH", "/home/dan/watchdog/certs/api.travelnet.dev.crt")

# --- PC (Wake-on-LAN) ---
PC_MAC = os.getenv("PC_MAC", "XX:XX:XX:XX:XX:XX")
PC_TAILSCALE_HOST = os.getenv("PC_TAILSCALE_HOST", "dan-pc.tail186ff8.ts.net")
PC_SSH_USER = os.getenv("PC_SSH_USER", "dan")

# --- Internet check ---
INTERNET_CHECK_HOST = "8.8.8.8"

# --- Pushcut ---
PUSHCUT_WEBHOOK_URL = os.getenv("PUSHCUT_WEBHOOK_URL", "")

# --- Monitoring intervals ---
CHECK_INTERVAL_SECONDS = 58       # how often to run checks
FAILURE_THRESHOLD_LADDER = [3, 5, 7, 10, 15, 25, 35] # Escalation failures to trigger each new action
RECOVERY_COOLDOWN_SECONDS = int(os.getenv("RECOVERY_COOLDOWN_SECONDS", "300"))   # min time between recovery attempts
RECOVERY_THRESHOLD = int(os.getenv("RECOVERY_THRESHOLD", "2"))   # consecutive healthy cycles before recovery notification
PREFECT_ALERT_THRESHOLD = 3   # consecutive failures before alert

# --- Incident history (incidents.py): closed outages as JSON lines, the open one saved as it changes ---
INCIDENT_LOG_PATH = os.getenv("WATCHDOG_INCIDENT_LOG", "/home/dan/watchdog/incidents.jsonl")
INCIDENT_OPEN_PATH = os.getenv("WATCHDOG_INCIDENT_OPEN", "/home/dan/watchdog/incident_open.json")
# Optional: a Tailscale login allowed to use the protected routes without the token, when the request arrives through Tailscale
# Serve on this Pi (the proxy puts the caller's login in a header). Empty (the default) = off: only the token works.
ADMIN_TAILSCALE_LOGIN = os.getenv("ADMIN_TAILSCALE_LOGIN", "").strip()
# The tailnet addresses (comma-separated, IPv4 and IPv6) of the devices that login may use without the token. A device that is
# not listed is asked for the token. Empty (the default) = no device is signed in automatically.
ADMIN_TAILSCALE_DEVICES = os.getenv("ADMIN_TAILSCALE_DEVICES", "")
ACTION_LOG_PATH = os.getenv("WATCHDOG_ACTION_LOG", "/home/dan/watchdog/actions.jsonl")   # audit trail of admin-page actions
OUTAGE_LOG_PATH = os.getenv("WATCHDOG_OUTAGE_LOG", "/home/dan/watchdog/outages.jsonl")   # internet outages and their kind (outagewatch.py)
OUTAGE_OPEN_PATH = os.getenv("WATCHDOG_OUTAGE_OPEN", "/home/dan/watchdog/outage_open.json")
CONNLOG_PATH = os.getenv("WATCHDOG_CONNLOG", "/home/dan/watchdog/connectivity.jsonl")   # router + 1.1.1.1 log (connlog.py)
ROUTER_HOST = os.getenv("WATCHDOG_ROUTER_HOST", "")          # empty = the default gateway from `ip route`
PUBLIC_PING_HOST = "1.1.1.1"
HISTORY_PATH = os.getenv("WATCHDOG_HISTORY", "/home/dan/watchdog/history.jsonl")   # check transitions for the admin page

# --- Escalation state and the power-cycle cap ---
STATE_PATH = os.getenv("WATCHDOG_STATE_PATH", "/home/dan/watchdog/state.json")
STATE_MAX_AGE_SECONDS = int(os.getenv("STATE_MAX_AGE_SECONDS", "900"))   # older saved counters are dropped
MAX_AUTO_POWER_CYCLES = int(os.getenv("MAX_AUTO_POWER_CYCLES", "2"))      # automatic power cycles per outage
POWER_CYCLE_REARM_SECONDS = int(os.getenv("POWER_CYCLE_REARM_SECONDS", str(24 * 3600)))
STARTUP_ALERT_QUIET_SECONDS = int(os.getenv("STARTUP_ALERT_QUIET_SECONDS", str(6 * 3600)))   # at most one "started" push per window
FINAL_ALERT_REPEAT_SECONDS = int(os.getenv("FINAL_ALERT_REPEAT_SECONDS", str(3 * 3600)))

# --- Per-check confirmed-down thresholds ---
INTERNET_FAIL_THRESHOLD  = int(os.getenv("INTERNET_FAIL_THRESHOLD",  "2"))
API_FAIL_THRESHOLD       = int(os.getenv("API_FAIL_THRESHOLD",       "2"))
SSH_FAIL_THRESHOLD       = int(os.getenv("SSH_FAIL_THRESHOLD",       "2"))

# --- TLS certificate expiry monitoring ---
CERT_WARN_DAYS     = 21   # alert when fewer than this many days remain
CERT_CRITICAL_DAYS = 7    # escalate to critical below this threshold
CERT_CHECK_PATHS   = [    # (display_name, local_path_on_watchdog_pi)
    ("api.travelnet.dev", "/home/dan/watchdog/certs/api.travelnet.dev.crt"),
]

# --- Host observer (readiness polling, flapping, reminders, self-health) ---
# Dedicated, command-restricted key for the main Pi's tn-watchdog-gate (fallback when the API is down).
GATE_SSH_KEY = os.getenv("GATE_SSH_KEY", "/home/dan/.ssh/watchdog_gate_id")
# Healthchecks.io check used as the second alert channel (email): /fail while a critical issue is open.
ALERT_EMAIL_HC_URL = os.getenv("ALERT_EMAIL_HC_URL", "")          # empty = email channel off
HOST_POLL_CYCLES = int(os.getenv("HOST_POLL_CYCLES", "3"))         # poll /metadata/readiness every N cycles
HOST_CONFIRM_POLLS = int(os.getenv("HOST_CONFIRM_POLLS", "2"))     # consecutive bad polls before alerting
REMINDER_SECONDS = int(os.getenv("REMINDER_SECONDS", str(4 * 3600)))
SELFCHECK_CYCLES = int(os.getenv("SELFCHECK_CYCLES", "5"))
FLAP_WINDOW_SECONDS = int(os.getenv("FLAP_WINDOW_SECONDS", "1800"))
FLAP_MIN_TRANSITIONS = int(os.getenv("FLAP_MIN_TRANSITIONS", "4"))  # healthy<->unhealthy flips in the window
# Data-gap watch (datawatch.py): how often to read /metadata/status, and how many hours of silence per stream is
# worth a warning. Override with DATA_STALE_HOURS="location_overland=8,health=36" (only the named streams change).
DATA_POLL_CYCLES = int(os.getenv("DATA_POLL_CYCLES", "10"))        # about every 10 minutes
_DATA_LIMITS_DEFAULT = {"location_overland": 8, "location_shortcuts": 36, "health": 36, "workouts": 14 * 24,
                        "transactions": 21 * 24, "fx_rates": 5 * 24}


def _parse_limits(raw: str) -> dict:
    limits = dict(_DATA_LIMITS_DEFAULT)
    for part in raw.split(","):
        key, _, value = part.partition("=")
        try:
            if key.strip() in limits and float(value) > 0:
                limits[key.strip()] = float(value)
        except ValueError:
            pass
    return limits


DATA_STALE_HOURS = _parse_limits(os.getenv("DATA_STALE_HOURS", ""))
MAINTENANCE_PATH = os.getenv("WATCHDOG_MAINTENANCE_PATH", "/home/dan/watchdog/maintenance.json")
HOST_REPORT_STALE_SECONDS = 45 * 60
# Cross-check of the host monitor (crosscheck.py): how often to ask the gate's read-only `probe` verb, and what the
# probe is held to. These mirror the host monitor's own limits on purpose, so a disagreement means a missed alert.
XCHECK_POLL_CYCLES = int(os.getenv("XCHECK_POLL_CYCLES", "5"))
XCHECK_CONTAINERS = [c.strip() for c in os.getenv(
    "XCHECK_CONTAINERS", "server-prefect-worker-1,travelnet-nginx,travelnet-dashboard,travelnet,prefect-server,"
                         "trevor,constellation,travelnet-docker-proxy").split(",") if c.strip()]
XCHECK_MOUNTS = [m.strip() for m in os.getenv("XCHECK_MOUNTS", "/mnt/ssd,/mnt/linux").split(",") if m.strip()]
XCHECK_DISK_CRIT_PCT = float(os.getenv("XCHECK_DISK_CRIT_PCT", "90"))
XCHECK_BACKUP_MAX_HOURS = float(os.getenv("XCHECK_BACKUP_MAX_HOURS", "36"))
XCHECK_MARGIN_SECONDS = int(os.getenv("XCHECK_MARGIN_SECONDS", "120"))
XCHECK_CONFIRM_PROBES = int(os.getenv("XCHECK_CONFIRM_PROBES", "2"))
# Per-container recovery (container_recovery.py). Its OWN switch: "shadow" (default) only logs and pushes what it would
# do, even when ACTION_MODE is "live". It acts only when BOTH are "live".
# Approve-from-phone (approvals.py). "shadow" (default): proposals are only described in a push, with no button, and the
# /approve route refuses. "live": the push carries an Approve button whose link works once, for APPROVAL_TTL_SECONDS.
# APPROVAL_BASE_URL is where the PHONE reaches this Watchdog (its tailnet address and port, for example
# http://<watchdog tailnet name>:9001). Empty means no buttons are ever sent.
# Recovery coordinator (coordinator.py): one ledger of every action on the main Pi and a few cross-actor rules (one at a time,
# settling after an action, the ladder learns about the owner's and the phone's actions). "shadow" (default): a deferral is only
# counted and logged, everything proceeds as before. "live": it is enforced.
COORDINATOR = "live" if os.getenv("COORDINATOR", "shadow").strip().lower() == "live" else "shadow"
APPROVALS = "live" if os.getenv("APPROVALS", "shadow").strip().lower() == "live" else "shadow"
APPROVAL_TTL_SECONDS = int(os.getenv("APPROVAL_TTL_SECONDS", "1800"))
APPROVAL_BASE_URL = os.getenv("APPROVAL_BASE_URL", "").strip().rstrip("/")
CONTROL_BIND_HOST = os.getenv("CONTROL_BIND_HOST", "0.0.0.0")      # the control server's listen address
CONTAINER_RECOVERY = "live" if os.getenv("CONTAINER_RECOVERY", "shadow").strip().lower() == "live" else "shadow"
CONTAINER_RECOVERY_NAMES = [c.strip() for c in os.getenv(
    "CONTAINER_RECOVERY_NAMES", "server-prefect-worker-1,trevor,constellation").split(",") if c.strip()]
CONTAINER_GRACE_SECONDS = int(os.getenv("CONTAINER_GRACE_SECONDS", "900"))
CONTAINER_COOLDOWN_SECONDS = int(os.getenv("CONTAINER_COOLDOWN_SECONDS", "1200"))
CONTAINER_RESTART_BUDGET = int(os.getenv("CONTAINER_RESTART_BUDGET", "2"))
CONTAINER_BUDGET_WINDOW_SECONDS = int(os.getenv("CONTAINER_BUDGET_WINDOW_SECONDS", str(6 * 3600)))

# --- Recovery mode ---
# "shadow" (default): the legacy ladder and the old SSH key drive recovery; the new ladder only logs/pushes what it
# would have done. "live": the new ladder, the restricted gate key, overload hold and storage-trouble veto.
ACTION_MODE = "live" if os.getenv("ACTION_MODE", "shadow").strip().lower() == "live" else "shadow"
OVERLOAD_HOLD_SECONDS = int(os.getenv("OVERLOAD_HOLD_SECONDS", "1200"))
HOST_FRESH_SECONDS = int(os.getenv("HOST_FRESH_SECONDS", "600"))

# Which SSH key/path the Watchdog uses to reach the main Pi for its checks, log mirror and manual/legacy actions.
# "legacy" (default): the original full-shell key. "gate": only the restricted tn-watchdog-gate key and its fixed
# verbs (ping, check-prefect-serve, logs <container>, restart-stack, rebuild-stack, reboot-graceful, ...).
# Flip to "gate" only after the gate on the main Pi has the read-only verbs; then the old key can be removed.
SSH_TRANSPORT = "gate" if os.getenv("SSH_TRANSPORT", "legacy").strip().lower() == "gate" else "legacy"
