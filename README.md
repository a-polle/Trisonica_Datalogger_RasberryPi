# TriSonica Pi Datalogger

Headless 10 Hz datalogger for a LI-COR LI-550 TriSonica Mini ultrasonic anemometer on a Raspberry Pi 3B+. Designed for unattended outdoor deployments with automatic recovery after power loss.

## Features

- **10 Hz logging:** Reads the serial stream, flags invalid readings, and writes 6-hour rotating CSV files.
- **Web dashboard (port 8080):** Status page, latest readings, live stream, and CSV downloads.
- **HDMI status screen:** Local text display on `/dev/tty1` without a desktop or browser.
- **Shareable link:** Optional Tailscale Funnel access under a private URL prefix (all other paths return 404).
- **USB export:** Automatically copies and verifies recordings onto an attached USB drive, using the status LED to show progress.
- **Heartbeat monitor:** Periodically pings an external dead-man's switch while healthy.
- **Offsite backup:** Hourly pull from a collector machine over Tailscale using a read-only rsync key; files are never deleted.
- **Archive page:** Optional read-only CSV download page hosted on the collector.
- **Automated tests:** Unit tests for the logger, dashboard, archive server, and HDMI screen, plus collector integration tests.

## Architecture

Raspberry Pi systemd services:

- `trisonica-logger`: serial reader and CSV writer
- `trisonica-status`: web dashboard and HTTP API
- `trisonica-hdmi`: local console status screen
- `trisonica-usb-export`: automatic USB drive copy service
- `trisonica-alert`: periodic health check and heartbeat ping

Collector services:

- `trisonica-backup.timer`: hourly pull from the Pi (see [`backup_tools/`](backup_tools/))
- `trisonica-archive`: optional read-only web listing of the collector's CSV archive under a configured private prefix

## Setup

### 1. Deploy to the Pi

Run from a development machine. The script runs tests locally and on the Pi, copies changed files, and restarts only affected services:

```bash
./deploy.sh pi@<pi-hostname-or-ip>
```

### 2. Share the dashboard (optional)

```bash
echo 'PUBLIC_PREFIX=<private-path-segment>' | sudo tee /etc/trisonica-status.conf
sudo systemctl restart trisonica-status
sudo tailscale funnel --bg 8080     # approve once in browser
```

Routes are served under `/<PUBLIC_PREFIX>/`. Anyone with the URL can read the dashboard and CSV files; change `PUBLIC_PREFIX` and restart to revoke it. Leave `PUBLIC_PREFIX` unset for LAN-only access.

### 3. Heartbeat alerting (optional)

Create a check on a healthchecks.io-compatible service (5 min period, 15 min grace), then configure it on the Pi:

```bash
echo 'PING_URL=https://hc-ping.com/your-uuid' | sudo tee /etc/trisonica-alert.conf
sudo chown root:pi /etc/trisonica-alert.conf && sudo chmod 640 /etc/trisonica-alert.conf
sudo systemctl start trisonica-alert.service   # expect: heartbeat sent
```

The service runs as `pi`, so the config file must be group-readable by `pi`. Loopback and local-host URLs are rejected.

### 4. Offsite backup

See [`backup_tools/`](backup_tools/). Restrict the collector's SSH key in `~/.ssh/authorized_keys` on the Pi:

```text
command="/usr/local/bin/trisonica-backup-shell",restrict ssh-ed25519 AAAA... collector
```

This limits the key to `rrsync -ro /home/pi` (read-only rsync, no shell).

### 5. Read-only archive server (optional)

On the collector, write `/etc/trisonica-archive.conf` with a private path prefix and optional station link, then deploy:

```bash
sudo tee /etc/trisonica-archive.conf >/dev/null <<'EOF'
PUBLIC_PREFIX=<private-path-segment>
STATION_URL=https://station.example/<station-prefix>/
EOF
sudo chmod 0644 /etc/trisonica-archive.conf

./deploy_archive.sh <collector-host>
sudo tailscale funnel --bg --yes 8081
```

To link to the archive from the Pi dashboard, set `ARCHIVE_URL` in `/etc/trisonica-status.conf` and restart `trisonica-status`. Keep private URL prefixes out of source control.

## Files

- `trisonica_field_logger.py`: serial logger and CSV writer
- `trisonica_status_server.py`: web dashboard and HTTP API
- `trisonica_hdmi_status.py`: local HDMI status display
- `trisonica_alert.py`: external heartbeat monitor
- `trisonica_usb_export.py`: automatic USB export daemon
- `trisonica_backup.py`: collector backup script
- `trisonica_archive_server.py`: read-only archive server
- `trisonica-backup-shell`: SSH forced command wrapper
- `GPS_SETUP.md`: u-blox NEO-6M wiring and `gpsd`/`chrony` configuration
- `field_card.html`: printable field reference card
- `backup_tools/`: collector wrapper and integration tests
- `desktop/`: desktop logger, raw stream viewer, and plotting script

## License

See [LICENSE](LICENSE).
