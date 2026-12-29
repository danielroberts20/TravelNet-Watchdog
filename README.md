# Watchdog

![Watchdog](https://healthchecks.io/b/2/8bf6b246-5b94-40fa-822c-8c2837f80636.svg)

Monitors the TravelNet Raspberry Pi and takes automated recovery actions on failure.

## What it does

- Checks internet connectivity, Tailscale reachability, and TravelNet API health every 60 seconds
- Sends Pushcut alerts on failure
- Escalates through SSH docker restart → SSH reboot → Shelly power cycle
- Can wake or shut down the compute PC via WoL and SSH
- Runs as a systemd service on a dedicated Raspberry Pi 4B

## Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# edit .env with real values
```

## Control token

The control routes on port 9001 (`/action/*`, `/maintenance`) and the log routes (`/logs*`) require
`Authorization: Bearer <WATCHDOG_ADMIN_TOKEN>`. If the variable is unset those routes refuse every request
(503); they are never left open. The status page (`/`), `/status` and `/heartbeat` stay open. The web page asks for
the token when you use a control and keeps it in `sessionStorage` for the tab.

- `WATCHDOG_READ_TOKEN` (optional) is a second token that can only read the detail and log routes. The Dashboard uses it.
- `ADMIN_TAILSCALE_LOGIN` with `ADMIN_TAILSCALE_DEVICES` (optional) signs in the listed devices of that login without a
  token, through Tailscale Serve. The devices are tailnet addresses, separated by commas. With no device listed, nobody is
  signed in automatically.
- Requests that change something are accepted only from the Watchdog's own page or with the control token.

```bash
curl -X POST -H "Authorization: Bearer $WATCHDOG_ADMIN_TOKEN" http://<watchdog>:9001/maintenance
```

## Pico display Wi-Fi credentials

The Pico reads its Wi-Fi name and password from `pico/wifi_secrets.py`, which is not in git. Copy
`pico/wifi_secrets.example.py` to `pico/wifi_secrets.py`, fill it in, and copy it to the Pico next to `config.py`
(copy `wifi_secrets.py` first, then the new `config.py`, or the display cannot join the network).

## Running manually

```bash
source .venv/bin/activate
python watchdog.py
```

## Installing as a systemd service

```bash
sudo cp watchdog.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable watchdog
sudo systemctl start watchdog
sudo systemctl status watchdog
```
