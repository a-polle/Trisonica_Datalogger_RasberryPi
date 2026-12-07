#!/usr/bin/env python3
"""External dead-man's switch for the TriSonica field logger.

Polls the local dashboard's /api/status and pings an external monitor
(healthchecks.io or similar):

    healthy            -> ping
    recording stopped  -> ping /fail
    Pi/network down    -> no ping; monitor alerts on timeout

Configure /etc/trisonica-alert.conf:

    PING_URL=https://hc-ping.com/your-uuid-here

If unconfigured, logs once and exits 0. Python 3.7 stdlib only.
"""

import argparse
import getpass
import json
import logging
import os
import socket
import sys
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_CONFIG = "/etc/trisonica-alert.conf"

# Read the dashboard config to follow PUBLIC_PREFIX if set.
STATUS_CONFIG = "/etc/trisonica-status.conf"
DEFAULT_STATUS_BASE = "http://127.0.0.1:8080"
STATUS_PATH = "/api/status"

# Set by systemd StateDirectory=, with a fallback for manual runs.
STATE_DIR = os.environ.get("STATE_DIRECTORY") or "/var/lib/trisonica-alert"
COUNTER_FILE = "counter"

# Consecutive 'warn' checks before escalating (6 * 5 min = 30 min) to avoid
# paging on brief restart transients.
ESCALATE_AFTER = 6

HTTP_TIMEOUT_S = 15

log = logging.getLogger("trisonica-alert")


def read_config(path):
    """Parse KEY=VALUE lines. Missing or unreadable file yields {}."""
    values = {}
    try:
        with open(path) as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                values[key.strip()] = value.strip()
    except (IOError, OSError):
        return {}
    return values


def config_unreadable(path):
    """True if the file exists but cannot be read by this user (e.g. root-only 0600)."""
    return os.path.exists(path) and not os.access(path, os.R_OK)


def build_status_url(status_config=STATUS_CONFIG, base=DEFAULT_STATUS_BASE):
    """Where the dashboard's JSON lives, following its public prefix."""
    prefix = (read_config(status_config).get("PUBLIC_PREFIX") or "").strip()
    prefix = prefix.strip("/")
    if prefix:
        return "%s/%s%s" % (base.rstrip("/"), prefix, STATUS_PATH)
    return base.rstrip("/") + STATUS_PATH


# RFC 5737 / RFC 3849 documentation addresses used as controls to detect
# ip_nonlocal_bind (where binding any address succeeds). Never contacted.
NOT_ANY_MACHINE = {
    socket.AF_INET: "192.0.2.1",
    socket.AF_INET6: "2001:db8::1",
}


def _can_bind(family, address):
    """Return True if this host can bind *address* on an ephemeral UDP port."""
    probe = None
    try:
        probe = socket.socket(family, socket.SOCK_DGRAM)
        probe.bind((address, 0))
        return True
    except (socket.error, OSError):
        return False                        # EADDRNOTAVAIL: not a local address
    finally:
        if probe is not None:
            try:
                probe.close()
            except OSError:
                pass


def is_local_address(host):
    """Return True if *host* resolves to an address local to this machine.

    Uses UDP bind() instead of connect() so 127.0.1.1 (Debian hostname entry)
    is recognized as local. Returns False if DNS fails or if ip_nonlocal_bind
    allows binding RFC 5737/3849 control addresses.
    """
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_UDP)
    except (socket.error, UnicodeError, ValueError):
        return False

    for family, _socktype, _proto, _canon, addr in infos:
        if family not in (socket.AF_INET, socket.AF_INET6):
            continue
        if not _can_bind(family, addr[0]):
            continue
        control = NOT_ANY_MACHINE.get(family)
        if control is not None and _can_bind(family, control):
            return False                    # binding proves nothing here
        return True
    return False


def points_at_itself(ping_url, status_url):
    """Return True if *ping_url* targets this station (loopback, status netloc, or local interface)."""
    try:
        ping = urllib.parse.urlparse(ping_url)
        status = urllib.parse.urlparse(status_url)
    except ValueError:
        return False
    host = (ping.hostname or "").lower()
    if not host:
        return False
    if host in ("127.0.0.1", "::1", "localhost"):
        return True
    if ping.netloc.lower() == status.netloc.lower():
        return True
    return is_local_address(host)


def read_counter(state_dir):
    """How many consecutive checks have been unhealthy."""
    try:
        with open(os.path.join(state_dir, COUNTER_FILE)) as fh:
            return int(fh.read().strip() or 0)
    except (IOError, OSError, ValueError):
        return 0


def write_counter(state_dir, count):
    """Persist the run of unhealthy checks; failure here is not fatal."""
    try:
        os.makedirs(state_dir, exist_ok=True)
        with open(os.path.join(state_dir, COUNTER_FILE), "w") as fh:
            fh.write("%d" % count)
    except (IOError, OSError) as exc:
        log.warning("cannot record state in %s (%s) - a warning will need to "
                    "re-accumulate from zero", state_dir, exc)


def fetch_status(url):
    """Return the dashboard's status dict, or None if it cannot be read."""
    try:
        with urllib.request.urlopen(url, timeout=HTTP_TIMEOUT_S) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        log.warning("cannot read %s (%s)", url, exc)
        return None


def decide(status, count):
    """Return (alarm, summary, new_count) for a status dict.

    A missing status (None) increments the warning counter so brief dashboard
    restarts do not trigger immediate alerts.
    """
    if status is None:
        count += 1
        summary = ("The status dashboard on the Pi is not answering "
                   "(check %d of %d before this raises the alarm)"
                   % (count, ESCALATE_AFTER))
        return count >= ESCALATE_AFTER, summary, count

    health = status.get("health") or {}
    # alarm_level leaves out a known temperature/humidity/pressure fault, so
    # that fault cannot keep the monitor in alarm and hide a real outage.
    # Older status servers do not send it.
    if "alarm_level" in health:
        level = health.get("alarm_level", "unknown")
        reasons = health.get("alarm_reasons") or []
    else:
        level = health.get("level", "unknown")
        reasons = health.get("reasons") or []

    if level == "ok":
        return False, "Recording normally.", 0

    detail = "\n".join("- %s" % r for r in reasons) or "- no reason given"

    if level == "bad":
        return True, "MEASUREMENTS ARE NOT BEING RECORDED\n\n%s" % detail, 0

    # warn, or a level this version does not recognise
    count += 1
    if count >= ESCALATE_AFTER:
        return True, ("Unresolved for %d consecutive checks:\n\n%s"
                      % (count, detail)), count
    return False, ("Attention needed (check %d of %d):\n\n%s"
                   % (count, ESCALATE_AFTER, detail)), count


def build_body(status, summary):
    """Compose the text the monitor will put in its email."""
    lines = [summary, ""]
    if status:
        system = status.get("system") or {}
        recording = status.get("recording") or {}
        disk = status.get("disk") or {}
        health = status.get("health") or {}
        age = health.get("data_age_s")
        lines.append("station : %s, %s"
                     % (system.get("hostname", "?"), system.get("uptime", "?")))
        if age is not None:
            lines.append("last row: %.0f s ago (%s)"
                         % (age, recording.get("newest_file", "?")))
        if disk.get("free_mb") is not None:
            lines.append("card    : %.0f MB free, about %s days"
                         % (disk["free_mb"], disk.get("estimated_days", "?")))
        lines.append("checked : %s" % system.get("timestamp_utc", "?"))
    return "\n".join(lines)


def ping(base_url, body, alarm):
    """Send heartbeat (or /fail on alarm) to the monitor. Returns True if accepted."""
    url = base_url.rstrip("/") + "/fail" if alarm else base_url
    data = body.encode("utf-8")[:10000]  # cap payload size for external monitors
    try:
        request = urllib.request.Request(url, data=data)
        with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT_S) as resp:
            resp.read()
        return True
    except urllib.error.HTTPError as exc:
        log.warning("monitor rejected the ping: HTTP %s", exc.code)
    except Exception as exc:
        # Monitor will alert on missing heartbeat if unreachable.
        log.warning("cannot reach the monitor (%s)", exc)
    return False


def main():
    parser = argparse.ArgumentParser(
        description="Heartbeat the TriSonica station to an external monitor")
    parser.add_argument("--config", default=DEFAULT_CONFIG,
                        help="file holding PING_URL (default: %(default)s)")
    parser.add_argument("--status-url",
                        help="dashboard JSON endpoint (default: derived from "
                             "%s so it follows PUBLIC_PREFIX)" % STATUS_CONFIG)
    parser.add_argument("--status-config", default=STATUS_CONFIG,
                        help="dashboard config to read PUBLIC_PREFIX from")
    parser.add_argument("--state-dir", default=STATE_DIR,
                        help="where the warning counter is kept")
    parser.add_argument("--dry-run", action="store_true",
                        help="decide and print, but do not ping")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)

    config = read_config(args.config)
    ping_url = config.get("PING_URL", "")
    status_url = args.status_url or build_status_url(args.status_config)

    if not ping_url and config_unreadable(args.config):
        log.error("%s exists but is not readable by this service (running as "
                  "%s). Alerting is OFF. Fix with: sudo chown root:%s %s && "
                  "sudo chmod 640 %s",
                  args.config, getpass.getuser(), getpass.getuser(),
                  args.config, args.config)
        return 1

    if not ping_url and not args.dry_run:
        log.info("no PING_URL in %s - nothing to report to. Add one to start "
                 "alerting.", args.config)
        return 0

    if ping_url and points_at_itself(ping_url, status_url):
        log.error("PING_URL in %s points at this station (%s). A dead-man's "
                  "switch has to report to something that stays up when this "
                  "unit does not - a healthchecks.io check or equivalent. "
                  "Not pinging.", args.config, ping_url)
        return 1

    status = fetch_status(status_url)
    count = read_counter(args.state_dir)
    alarm, summary, count = decide(status, count)
    write_counter(args.state_dir, count)
    body = build_body(status, summary)

    if args.dry_run:
        print("alarm: %s\n%s" % (alarm, body))
        return 0

    if ping(ping_url, body, alarm):
        log.info("%s: %s", "ALARM sent" if alarm else "heartbeat sent",
                 summary.splitlines()[0])
    return 0


if __name__ == "__main__":
    sys.exit(main() or 0)
