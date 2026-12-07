#!/usr/bin/env python3
"""Read-only status dashboard and CSV file server for the TriSonica logger.

Routes (optionally mounted below PUBLIC_PREFIX):
    /             status dashboard
    /data/        CSV file listing and downloads
    /download-all streamed .tar.gz of all CSVs
    /live         auto-updating view of newest rows
    /api/status   JSON health and metrics snapshot

GET-only; reads system/journal state and files inside data_dir.
Targets Python 3.7 (Raspbian Buster), stdlib only.
"""

import argparse
import datetime
import glob
import html
import http.server
import json
import logging
import os
import re
import signal
import socketserver
import subprocess
import sys
import tarfile
import threading
import time
from urllib.parse import quote as _url_quote
from urllib.parse import unquote as _url_unquote
from urllib.parse import urlsplit

# Configuration

DEFAULT_PORT = 8080
DEFAULT_DATA_DIR = "/home/pi/trisonica-data"
DEFAULT_BIND = "0.0.0.0"

DEFAULT_CONFIG = "/etc/trisonica-status.conf"

# Optional secret path prefix (PUBLIC_PREFIX=token -> /token/). Paths outside
# the prefix return 404. Empty string serves at root (LAN/Tailscale use).
LINK_PREFIX = ""

# Optional HTTPS URL for the off-site archive server, loaded from config.
ARCHIVE_URL = ""

# Estimated recording rate (~149 bytes/row at 10 Hz).
MB_PER_DAY = 122.0

# Storage thresholds matching trisonica_field_logger.py (MIN_FREE_MB and 7 days).
CARD_FULL_MB = 150.0
CARD_LOW_MB = MB_PER_DAY * 7

MONITORED_SERVICES = (
    "trisonica-logger",
    "trisonica-usb-export",
    "gpsd",
    "chrony",
    "tailscaled",
)

CACHE_TTL_S = 10                  # status cache TTL (seconds)
REFRESH_INTERVAL_S = 60           # HTML meta-refresh interval (seconds)
SUBPROCESS_TIMEOUT_S = 10         # systemctl/journalctl timeout (seconds)

# Max age of the newest CSV before recording is flagged as stopped (logger fsyncs every 5 s).
DATA_STALE_S = 120.0

# Max age of the logger's 5-minute journal status line before values are treated as stale.
STATUS_STALE_S = 660.0

LIVE_ROWS = 25

# Window of recent rows (~1 min at 10 Hz) used to separate wind vs T/H/P flags.
FLAG_WINDOW_ROWS = 600
WIND_FLAG_KEYS = frozenset(("S", "S2", "D", "U", "V", "W"))
THERMO_FLAG_KEYS = frozenset(("T", "H", "P"))

# Socket timeout for normal requests; raised for large CSV / tar.gz downloads.
REQUEST_TIMEOUT_S = 30
BULK_TRANSFER_TIMEOUT_S = 600

# Cap concurrent worker threads so slow/abusive clients cannot exhaust FDs.
MAX_CONCURRENT_REQUESTS = 48

log = logging.getLogger("trisonica-status")


# Public prefix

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


def normalize_prefix(raw):
    """Return '' or '/segment', rejecting multi-segment or relative path tokens."""
    token = (raw or "").strip().strip("/")
    if not token:
        return ""
    if not re.match(r"^[A-Za-z0-9._~-]+$", token):
        raise ValueError(
            "PUBLIC_PREFIX must be a single path segment of letters, digits, "
            "'.', '_', '~' or '-'; got %r" % raw)
    if set(token) == {"."}:
        raise ValueError("PUBLIC_PREFIX cannot be %r" % raw)
    return "/" + token


def normalize_archive_url(raw):
    """Return a safe HTTPS archive URL, or '' when none is configured."""
    value = (raw or "").strip()
    if not value:
        return ""
    parsed = urlsplit(value)
    if (parsed.scheme != "https" or not parsed.netloc or parsed.username or
            parsed.password or parsed.query or parsed.fragment):
        raise ValueError("ARCHIVE_URL must be a plain HTTPS URL")
    return value.rstrip("/") + "/"


def _link(path):
    """Return an absolute in-app URL prefixed with LINK_PREFIX if set."""
    if path == "/":
        return LINK_PREFIX + "/" if LINK_PREFIX else "/"
    return LINK_PREFIX + path


# Status gathering (each helper returns a dict and never raises)

def _run(cmd, timeout=SUBPROCESS_TIMEOUT_S):
    """Run a command and return its stripped stdout, or '' on any failure."""
    proc = None
    try:
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        out, _ = proc.communicate(timeout=timeout)
        return out.decode("utf-8", "replace").strip()
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
            proc.communicate(timeout=1)
        except Exception:
            pass
        return ""
    except Exception:
        return ""


def _tail_lines(path, count):
    """Return the last *count* non-empty complete lines of *path*, oldest first."""
    block = 8192
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            end = fh.tell()
            data = b""
            while end > 0 and data.count(b"\n") <= count:
                step = min(block, end)
                end -= step
                fh.seek(end)
                data = fh.read(step) + data
    except (IOError, OSError):
        return []
    text = data.decode("utf-8", "replace")
    lines = [ln for ln in text.splitlines() if ln.strip()]
    # Drop trailing partial row if the logger is mid-write.
    if data and not data.endswith(b"\n") and lines:
        lines = lines[:-1]
    # Drop leading partial line when reading backwards in chunks.
    if end > 0 and lines:
        lines = lines[1:]
    return lines[-count:]


def _fmt_age(seconds):
    """Format an age in seconds as a short human-readable string."""
    if seconds is None:
        return "never"
    seconds = int(seconds)
    if seconds < 60:
        return "%d s" % seconds
    if seconds < 3600:
        return "%d min" % (seconds // 60)
    if seconds < 86400:
        return "%d h %d min" % (seconds // 3600, (seconds % 3600) // 60)
    return "%d d %d h" % (seconds // 86400, (seconds % 86400) // 3600)


def get_service_states():
    """Return {service_name: 'active' | 'inactive' | 'failed' | ...}.

    All services are queried in a single systemctl call to minimise
    subprocess overhead on the Pi.
    """
    text = _run(["systemctl", "is-active"] + list(MONITORED_SERVICES))
    lines = text.splitlines() if text else []
    states = {}
    for i, svc in enumerate(MONITORED_SERVICES):
        states[svc] = lines[i].strip() if i < len(lines) else "unknown"
    return states


def _unescape_mount_field(text):
    """mountinfo octal-escapes space, tab, newline and backslash."""
    for code, char in (("\\040", " "), ("\\011", "\t"),
                       ("\\012", "\n"), ("\\134", "\\")):
        text = text.replace(code, char)
    return text


def filesystem_read_only(path, mountinfo="/proc/self/mountinfo"):
    """Return True if the superblock carrying *path* is mounted read-only.

    Reads superblock options from /proc/self/mountinfo instead of statvfs
    ST_RDONLY, because ProtectHome=read-only sets the per-mount flag even
    when the underlying ext4 filesystem is rw. Returns False if unreadable.
    """
    try:
        target = os.path.realpath(path)
    except OSError:
        target = path
    best = -1
    read_only = False
    try:
        with open(mountinfo) as fh:
            for line in fh:
                fields = line.split()
                try:
                    sep = fields.index("-")
                except ValueError:
                    continue
                # fstype, source and super options follow the separator.
                if len(fields) <= sep + 3 or sep < 6:
                    continue
                point = _unescape_mount_field(fields[4])
                if target != point and not target.startswith(
                        point.rstrip("/") + "/"):
                    continue
                if len(point) <= best:      # keep the most specific mount
                    continue
                best = len(point)
                read_only = "ro" in fields[sep + 3].split(",")
    except (IOError, OSError, IndexError):
        return False
    return read_only


def get_disk_info(data_dir):
    """Return disk-space metrics for the partition holding *data_dir*."""
    try:
        st = os.statvfs(data_dir)
    except OSError:
        return {}
    free_mb = (st.f_bavail * st.f_frsize) / (1024.0 * 1024.0)
    total_mb = (st.f_blocks * st.f_frsize) / (1024.0 * 1024.0)
    return {
        "free_mb": round(free_mb, 1),
        "total_mb": round(total_mb, 1),
        "used_mb": round(total_mb - free_mb, 1),
        "free_pct": round(100.0 * free_mb / total_mb, 1) if total_mb > 0 else 0,
        "estimated_days": round(free_mb / MB_PER_DAY, 1) if MB_PER_DAY > 0 else 0,
        # Check superblock mount state (ext4 remount-ro still reports free space).
        "read_only": filesystem_read_only(data_dir),
    }


def get_data_files(data_dir):
    """Return a list of dicts describing each CSV in *data_dir*, oldest first."""
    result = []
    try:
        paths = sorted(glob.glob(os.path.join(data_dir, "*.csv")))
    except Exception:
        return result
    for path in paths:
        try:
            st = os.stat(path)
            result.append({
                "name": os.path.basename(path),
                "size_bytes": st.st_size,
                "mtime_epoch": st.st_mtime,
                "mtime_utc": datetime.datetime.utcfromtimestamp(
                    st.st_mtime).strftime("%Y-%m-%d %H:%M UTC"),
            })
        except OSError:
            continue
    return result


def get_recording_info(files):
    """Return metadata for the newest CSV by mtime (not filename, to survive clock jumps)."""
    newest = None
    for entry in files:
        stamp = entry.get("mtime_epoch")
        if stamp is None:
            continue
        if newest is None or stamp > newest.get("mtime_epoch", 0):
            newest = entry
    if newest is None:
        return {}
    return {
        "newest_file": newest["name"],
        "newest_mtime_epoch": newest["mtime_epoch"],
        "newest_size_bytes": newest.get("size_bytes", 0),
    }


# Fields displayed on the Current Conditions card: (csv_key, label, unit, decimals).
READING_FIELDS = (
    ("S", "wind speed", "m/s", 2),
    ("D", "direction", "°", 0),
    ("T", "temperature", "°C", 1),
    ("H", "humidity", "%", 0),
    ("P", "pressure", "hPa", 0),
)


def get_latest_reading(data_dir, files=None):
    """Parse the newest CSV row into display values, omitting -99.x sentinels."""
    if files is None:
        files = get_data_files(data_dir)
    info = get_recording_info(files)
    name = info.get("newest_file")
    if not name:
        return {}
    path = os.path.join(data_dir, name)

    try:
        with open(path, "r") as fh:
            header = fh.readline().strip()
    except (IOError, OSError):
        return {}
    if not header:
        return {}
    columns = header.split(",")

    rows = _tail_lines(path, 1)
    if not rows or rows[0].strip() == header:
        return {}
    values = rows[0].split(",")
    if len(values) != len(columns):
        return {}
    row = dict(zip(columns, values))

    reading = {}
    for key, label, unit, digits in READING_FIELDS:
        raw = (row.get(key) or "").strip()
        try:
            number = float(raw)
        except ValueError:
            continue
        if number <= -99.0:
            continue
        reading[key] = {"label": label, "unit": unit,
                        "value": round(number, digits)}

    stamp = (row.get("timestamp_utc") or "").strip()
    return {
        "values": reading,
        "timestamp_utc": stamp,
        "time_synced": (row.get("time_synced") or "").strip() == "1",
        "flags": (row.get("flags") or "").strip(),
        "source_file": name,
    }


def get_recent_flags(data_dir, files=None):
    """Share of recent rows that carry wind flags and T/H/P flags.

    Returns {} when there is nothing to judge, so callers fall back to the
    logger's cumulative figure.
    """
    if files is None:
        files = get_data_files(data_dir)
    name = get_recording_info(files).get("newest_file")
    if not name:
        return {}
    path = os.path.join(data_dir, name)
    try:
        with open(path, "r") as fh:
            columns = fh.readline().strip().split(",")
    except (IOError, OSError):
        return {}
    if "flags" not in columns:
        return {}
    idx = columns.index("flags")
    rows = wind = thermo = 0
    for line in _tail_lines(path, FLAG_WINDOW_ROWS):
        values = line.split(",")
        if len(values) != len(columns) or values[0] == columns[0]:
            continue
        rows += 1
        keys = set(part.split(":", 1)[0].strip()
                   for part in values[idx].split(";") if part.strip())
        if keys & WIND_FLAG_KEYS:
            wind += 1
        if keys & THERMO_FLAG_KEYS:
            thermo += 1
    if not rows:
        return {}
    return {"rows": rows,
            "wind_pct": 100.0 * wind / rows,
            "thermo_pct": 100.0 * thermo / rows}


def data_age_s(status):
    """Seconds since the newest CSV was modified, computed dynamically at call time."""
    stamp = status.get("recording", {}).get("newest_mtime_epoch")
    if stamp is None:
        return None
    return max(0.0, time.time() - stamp)


def _parse_status_line(line):
    """Extract structured fields from a logger status line."""
    fields = {}
    m = re.search(r"(\d+) rows", line)
    if m:
        fields["total_rows"] = int(m.group(1))
    m = re.search(r"([\d.]+) Hz", line)
    if m:
        fields["sample_rate_hz"] = float(m.group(1))
    m = re.search(r"([\d.]+)% bad", line)
    if m:
        fields["bad_pct"] = float(m.group(1))
    m = re.search(r"gps=(\w+)", line)
    if m:
        fields["gps_state"] = m.group(1)
    m = re.search(r"sats=(\d+)", line)
    if m:
        fields["gps_sats"] = int(m.group(1))
    m = re.search(r"time=(\w+)\(synced=(\w+)\)", line)
    if m:
        fields["time_source"] = m.group(1)
        fields["time_synced"] = m.group(2) == "True"
    m = re.search(r"([\d.]+) MB free", line)
    if m:
        fields["logger_free_mb"] = float(m.group(1))
    return fields


def _parse_log_time(line):
    """Epoch seconds from a logger line's leading timestamp, or None.

    The logger formats with %(asctime)s, which is local time; time.mktime
    interprets the parsed struct as local time too, so the pair stays correct
    whatever the unit's timezone is set to.
    """
    m = re.match(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})", line)
    if not m:
        return None
    try:
        return time.mktime(time.strptime(m.group(1), "%Y-%m-%d %H:%M:%S"))
    except (ValueError, OverflowError):
        return None


def get_logger_status():
    """Parse the latest logger status from journalctl output."""
    text = _run([
        "journalctl", "-u", "trisonica-logger",
        "-n", "100", "--no-pager", "-o", "cat",
    ])
    if not text:
        return {}

    result = {}
    all_lines = text.splitlines()

    # Find the most recent status line (they appear every 5 minutes).
    for line in reversed(all_lines):
        if "status:" in line and "Hz" in line:
            result["status_line"] = line.strip()
            result["status_time_epoch"] = _parse_log_time(line)
            result.update(_parse_status_line(line))
            break

    # Keep the last several log lines for context.
    recent = []
    for line in all_lines[-15:]:
        stripped = line.strip()
        if stripped:
            recent.append(stripped)
    if recent:
        result["recent_log"] = recent

    return result


def get_system_info():
    """Return hostname, uptime and timestamps."""
    return {
        "hostname": _run(["hostname"]) or "unknown",
        "uptime": _run(["uptime", "-p"]) or "unknown",
        "timestamp_utc": datetime.datetime.utcnow().strftime(
            "%Y-%m-%d %H:%M:%S UTC"),
    }


def gather_status(data_dir):
    """Assemble all status information into a single dict."""
    files = get_data_files(data_dir)
    return {
        "system": get_system_info(),
        "services": get_service_states(),
        "disk": get_disk_info(data_dir),
        "logger": get_logger_status(),
        "recording": get_recording_info(files),
        "reading": get_latest_reading(data_dir, files),
        "flags_recent": get_recent_flags(data_dir, files),
        "files": files,
    }


def status_age_s(status):
    """Seconds since the logger last printed a status line, or None."""
    stamp = status.get("logger", {}).get("status_time_epoch")
    if stamp is None:
        return None
    return max(0.0, time.time() - stamp)


def health_report(status, ignore_thermo=False):
    """Return ('ok'|'warn'|'bad', [reasons]) for the station.

    When *ignore_thermo* is True, T/H/P flag warnings are excluded (used by
    trisonica_alert.py so a known T/H/P sensor fault does not mask outages).
    """
    services = status.get("services", {})
    li = status.get("logger", {})   # logger info
    disk = status.get("disk", {})
    bad = []
    warn = []

    # Check storage state first so a full or read-only card explains stopped writes.
    free = disk.get("free_mb", -1)
    stopped_because = None
    if disk.get("read_only"):
        stopped_because = ("The SD card has gone read-only, which means it has "
                           "developed errors. Data already recorded is safe, "
                           "but nothing further can be written and freeing "
                           "space will not help - the card has to be replaced")
    elif 0 <= free < CARD_FULL_MB:
        stopped_because = ("The card is full - the logger has stopped writing "
                           "rather than delete anything, so measurements are "
                           "being lost until it is emptied or swapped")
    if stopped_because:
        bad.append(stopped_because)
    elif 0 < free < CARD_LOW_MB:
        warn.append("The card is nearly full - about %.0f days left"
                    % disk.get("estimated_days", 0))

    # Check whether the active CSV is still growing.
    age = data_age_s(status)
    if age is None:
        bad.append("No data file has ever been written - the anemometer has "
                   "never been connected")
    elif age > DATA_STALE_S:
        if stopped_because:
            bad.append("Nothing has been recorded for %s, which the card "
                       "fault above explains" % _fmt_age(age))
        else:
            bad.append("Nothing recorded for %s - check the anemometer's USB "
                       "connection" % _fmt_age(age))

    if services.get("trisonica-logger") != "active":
        bad.append("The logger service is not running (%s)"
                   % services.get("trisonica-logger", "unknown"))

    # Check logger metrics from journald if the latest status line is fresh.
    stale = status_age_s(status)
    if li.get("status_line") and stale is not None and stale > STATUS_STALE_S:
        warn.append("The logger has not reported in for %s - the measurement "
                    "figures below are that old" % _fmt_age(stale))
    else:
        rate = li.get("sample_rate_hz")
        if rate is not None and rate < 5.0:
            warn.append("Sample rate is %.1f Hz, well below the expected 10 Hz"
                        % rate)
        recent = status.get("flags_recent") or {}
        bad_pct = li.get("bad_pct")
        if not recent.get("rows") and bad_pct is not None and bad_pct > 1.0:
            warn.append("%.1f%% of readings are flagged bad - check the "
                        "measurement heads for obstructions" % bad_pct)
        if li.get("time_synced") is False:
            warn.append("The clock is not verified - timestamps in the data "
                        "are marked untrustworthy")

    recent = status.get("flags_recent") or {}
    if recent.get("rows"):
        if recent.get("wind_pct", 0.0) > 1.0:
            warn.append("%.1f%% of recent wind readings are flagged - check "
                        "the measurement heads for obstructions"
                        % recent["wind_pct"])
        if recent.get("thermo_pct", 0.0) > 1.0 and not ignore_thermo:
            warn.append("Temperature, humidity or pressure is flagged in "
                        "%.0f%% of recent readings. Wind flags are reported "
                        "separately." % recent["thermo_pct"])

    if services.get("trisonica-usb-export") != "active":
        warn.append("USB export is not running - a stick plugged in on site "
                    "will not be copied to")

    if bad:
        return "bad", bad + warn
    if warn:
        return "warn", warn
    return "ok", []


def overall_health(status):
    """Classify system health as 'ok', 'warn', or 'bad'."""
    return health_report(status)[0]


# HTML rendering

_STYLESHEET = """\
*{box-sizing:border-box}
body{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,
  Helvetica,Arial,sans-serif;margin:0;padding:16px;background:#f5f5f5;
  color:#333;line-height:1.5}
.ctr{max-width:900px;margin:0 auto}
h1{margin:0 0 4px;font-size:1.5em}
h2{margin:18px 0 8px;font-size:1.15em;border-bottom:1px solid #ddd;
  padding-bottom:4px}
.hdr{background:#fff;padding:16px 20px;border-radius:8px;
  margin-bottom:16px;box-shadow:0 1px 3px rgba(0,0,0,.1)}
.card{background:#fff;padding:14px 20px;border-radius:8px;
  margin-bottom:14px;box-shadow:0 1px 3px rgba(0,0,0,.1)}
.ok{border-left:4px solid #4caf50}
.warn{border-left:4px solid #ff9800}
.bad{border-left:4px solid #f44336}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));
  gap:12px;margin:8px 0}
.m{text-align:center}
.m .v{font-size:1.8em;font-weight:700}
.m .l{font-size:.82em;color:#666}
table{width:100%;border-collapse:collapse}
th,td{text-align:left;padding:7px 10px;border-bottom:1px solid #eee}
th{font-weight:600;color:#666;font-size:.82em;text-transform:uppercase}
tr:hover{background:#f9f9f9}
.r{text-align:right}
a{color:#1565c0;text-decoration:none}
a:hover{text-decoration:underline}
.log{font-family:"SF Mono",Consolas,"Liberation Mono",monospace;
  font-size:.78em;background:#263238;color:#e0e0e0;padding:12px;
  border-radius:6px;overflow-x:auto;white-space:pre-wrap;
  word-break:break-all;line-height:1.6}
.ft{text-align:center;color:#999;font-size:.78em;margin-top:16px}
.nav a{margin-right:14px}
.btn{display:inline-block;padding:7px 14px;background:#1565c0;color:#fff;
  border-radius:4px;text-decoration:none;font-size:.88em}
.btn:hover{background:#0d47a1;text-decoration:none}
.hm{font-size:.95em;margin:4px 0 0;font-weight:600}
.hok{color:#2e7d32}.hwn{color:#e65100}.hbd{color:#c62828}
.why{margin:6px 0 0;padding-left:20px}
.why li{margin:3px 0}
.stale{color:#e65100;font-size:.85em;margin:2px 0 0}
"""


def _page(title, body, refresh=0):
    """Wrap *body* HTML in a complete page."""
    meta = ""
    if refresh > 0:
        meta = '<meta http-equiv="refresh" content="%d">' % refresh
    return (
        "<!DOCTYPE html>\n"
        "<html lang=\"en\">\n<head>\n"
        '<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width,initial-scale=1">\n'
        "%s\n"
        "<title>%s</title>\n"
        "<style>%s</style>\n"
        "</head>\n<body>\n"
        '<div class="ctr">\n%s\n</div>\n'
        "</body>\n</html>\n"
    ) % (meta, html.escape(title), _STYLESHEET, body)


def _fmt_size(size_bytes):
    """Format a byte count as a human-readable string."""
    if size_bytes < 1024:
        return "%d B" % size_bytes
    if size_bytes < 1024 * 1024:
        return "%.1f KB" % (size_bytes / 1024.0)
    if size_bytes < 1024 * 1024 * 1024:
        return "%.1f MB" % (size_bytes / (1024.0 * 1024.0))
    return "%.2f GB" % (size_bytes / (1024.0 * 1024.0 * 1024.0))


def _health_msg(health):
    """Return (css_class, message) for the overall health state."""
    if health == "ok":
        return "hok", "Recording"
    if health == "warn":
        return "hwn", "Attention needed"
    return "hbd", "Not recording"


def render_dashboard(status):
    """Render the status dashboard page as an HTML string."""
    system = status.get("system", {})
    disk = status.get("disk", {})
    li = status.get("logger", {})   # logger info
    files = status.get("files", [])

    health, reasons = health_report(status)
    hcss, hmsg = _health_msg(health)
    p = []  # parts

    # Header
    p.append('<div class="hdr %s">' % health)
    p.append("<h1>TriSonica Weather Station</h1>")
    p.append('<p class="hm %s">%s</p>' % (hcss, html.escape(hmsg)))
    if reasons:
        p.append('<ul class="why">')
        for reason in reasons:
            p.append("<li>%s</li>" % html.escape(reason))
        p.append("</ul>")
    p.append("</div>")

    # Current conditions
    reading = status.get("reading") or {}
    values = reading.get("values") or {}
    if values:
        p.append('<div class="card">')
        p.append("<h2>Current Conditions</h2>")
        p.append('<div class="grid">')
        for key, _label, unit, digits in READING_FIELDS:
            item = values.get(key)
            if not item:
                continue
            shown = ("%%.%df" % digits) % item["value"]
            p.append('<div class="m"><div class="v">%s</div>'
                     '<div class="l">%s (%s)</div></div>'
                     % (html.escape(shown), html.escape(item["label"]),
                        html.escape(unit)))
        p.append("</div>")  # grid

        note = []
        if not reading.get("time_synced", True):
            note.append("Measurement time is not verified")
        if reading.get("flags"):
            note.append("The latest reading contains flagged values")
        if note:
            p.append("<p>%s</p>" % " &middot; ".join(note))
        p.append("</div>")

    # Recording
    p.append('<div class="card">')
    p.append("<h2>Recording</h2>")
    p.append('<div class="grid">')

    age = data_age_s(status)
    p.append('<div class="m"><div class="v">%s</div>'
             '<div class="l">last row</div></div>'
             % (html.escape(_fmt_age(age)) if age is not None else "never"))

    # Hide journal-derived figures once the latest logger status line is stale.
    stale = status_age_s(status)
    outdated = stale is not None and stale > STATUS_STALE_S

    rate = li.get("sample_rate_hz")
    p.append('<div class="m"><div class="v">%s</div>'
             '<div class="l">sample rate</div></div>'
             % ("%.2f" % rate if rate is not None and not outdated
                else "&mdash;"))

    recent = status.get("flags_recent") or {}
    if recent.get("rows"):
        for key, label in (("wind_pct", "wind flagged"),
                           ("thermo_pct", "T/H/P flagged")):
            p.append('<div class="m"><div class="v">%.1f%%</div>'
                     '<div class="l">%s</div></div>' % (recent[key], label))
    else:
        bad = li.get("bad_pct")
        p.append('<div class="m"><div class="v">%s</div>'
                 '<div class="l">flagged</div></div>'
                 % ("%.2f%%" % bad if bad is not None and not outdated
                    else "&mdash;"))

    p.append("</div>")  # grid

    if outdated:
        p.append('<p class="stale">Logger status: %s old.</p>' %
                 _fmt_age(stale))

    ts = li.get("time_source", "?")
    synced = li.get("time_synced")
    gps = li.get("gps_state", "?")
    if not synced:
        p.append('<p class="stale">Measurement time is not verified.</p>')
    if gps in ("nofix", "unreachable"):
        p.append("<p>Position is currently unavailable.</p>")
    p.append("</div>")

    # Storage
    p.append('<div class="card">')
    p.append("<h2>Storage</h2>")
    p.append('<div class="grid">')

    free = disk.get("free_mb")
    p.append('<div class="m"><div class="v">%s</div>'
             '<div class="l">free space</div></div>'
             % ("{:,.0f} MB".format(free) if free is not None else "&mdash;"))

    days = disk.get("estimated_days")
    p.append('<div class="m"><div class="v">%s</div>'
             '<div class="l">days left</div></div>'
             % ("~%.0f" % days if days is not None else "&mdash;"))

    total_bytes = sum(f.get("size_bytes", 0) for f in files)
    p.append('<div class="m"><div class="v">%d</div>'
             '<div class="l">files (%s)</div></div>'
             % (len(files), _fmt_size(total_bytes)))

    p.append("</div>")  # grid

    if disk.get("read_only"):
        p.append('<p class="stale">The card is mounted <strong>read-only</strong>'
                 ' - it has developed errors. The free space above is real but '
                 'unusable; the card has to be replaced.</p>')

    links = [
        '<a href="%s" class="btn">Data files</a>' % _link("/data/"),
        '<a href="%s" class="btn">Live rows</a>' % _link("/live"),
    ]
    if ARCHIVE_URL:
        links.append('<a href="%s" class="btn" rel="noreferrer">'
                     'Server archive</a>' % html.escape(ARCHIVE_URL, quote=True))
    p.append("<p>%s</p>" % " ".join(links))
    p.append("</div>")

    # Footer
    p.append('<p class="ft">Updated %s &middot; refreshes every %d s</p>'
             % (html.escape(system.get("timestamp_utc", "?")),
                REFRESH_INTERVAL_S))

    return _page(
        "TriSonica Weather Station",
        "\n".join(p),
        refresh=REFRESH_INTERVAL_S,
    )


def render_file_listing(files):
    """Render the data file listing page as an HTML string."""
    p = []
    p.append('<div class="nav">')
    p.append('<a href="%s">&larr; Back to status</a>' % _link("/"))
    p.append("</div>")

    p.append('<div class="hdr">')
    p.append("<h1>Data</h1>")
    total_bytes = sum(f.get("size_bytes", 0) for f in files)
    p.append("<p>%d files &middot; %s</p>" %
             (len(files), _fmt_size(total_bytes)))
    if files:
        p.append('<p><a href="%s" class="btn">' % _link("/download-all") +
                 'Download all (.tar.gz)</a></p>')
    p.append("</div>")

    if not files:
        p.append('<div class="card">')
        p.append("<p>No files yet.</p>")
        p.append("</div>")
    else:
        p.append('<div class="card">')
        p.append("<table>")
        p.append("<thead><tr>"
                 "<th>File</th>"
                 '<th class="r">Size</th>'
                 "<th>Modified</th>"
                 "</tr></thead>")
        p.append("<tbody>")
        for f in reversed(files):  # newest first
            name_escaped = html.escape(f["name"])
            href = _link("/data/%s" % _url_quote(f["name"], safe=""))
            p.append(
                "<tr>"
                '<td><a href="%s">%s</a></td>'
                '<td class="r">%s</td>'
                "<td>%s</td>"
                "</tr>" % (
                    html.escape(href), name_escaped,
                    _fmt_size(f.get("size_bytes", 0)),
                    html.escape(f.get("mtime_utc", "?"))))
        p.append("</tbody></table>")
        p.append("</div>")

    return _page("TriSonica Data Files", "\n".join(p))


def live_text(data_dir):
    """Return the header and newest rows of the active CSV as plain text."""
    info = get_recording_info(get_data_files(data_dir))
    name = info.get("newest_file")
    if not name:
        return "No data files yet."
    path = os.path.join(data_dir, name)
    rows = _tail_lines(path, LIVE_ROWS)
    if not rows:
        return "%s is empty." % name
    header = ""
    try:
        with open(path, "r") as fh:
            header = fh.readline().strip()
    except (IOError, OSError):
        pass
    # A single-line file is its own header; do not print it twice.
    if header and header not in rows:
        rows = [header] + rows
    return "\n".join(rows)


def render_live_page():
    """Render the auto-polling live data HTML page."""
    body = (
        '<div class="nav"><a href="%s">&larr; Back to status</a></div>\n'
        '<div class="hdr"><h1>Live Data</h1>'
        "<p>Latest %d rows &middot; every 2 s</p>"
        "</div>\n"
        '<div class="card"><div class="log" id="live">Loading&hellip;</div>'
        "</div>\n"
        "<script>\n"
        "function poll(){\n"
        "  var r = new XMLHttpRequest();\n"
        "  r.onload = function(){\n"
        "    document.getElementById('live').textContent = r.responseText;\n"
        "  };\n"
        "  r.onerror = function(){\n"
        "    document.getElementById('live').textContent =\n"
        "      'Live feed unavailable.';\n"
        "  };\n"
        "  r.open('GET', '%s?t=' + Date.now());\n"
        "  r.send();\n"
        "}\n"
        "poll(); setInterval(poll, 2000);\n"
        "</script>\n"
    ) % (_link("/"), LIVE_ROWS, _link("/api/live"))
    return _page("TriSonica Live Data", body)


# Status cache

class StatusCache(object):
    """Single-flight TTL cache around gather_status()."""

    WAIT_S = 30.0

    def __init__(self, data_dir, ttl=CACHE_TTL_S):
        self.data_dir = data_dir
        self.ttl = ttl
        self._lock = threading.Lock()
        self._ready = threading.Condition(self._lock)
        self._refreshing = False
        self._data = None
        self._time = 0.0

    def _fresh(self):
        return (self._data is not None
                and (time.monotonic() - self._time) < self.ttl)

    def get(self):
        deadline = time.monotonic() + self.WAIT_S
        with self._lock:
            while True:
                if self._fresh():
                    return self._data
                if not self._refreshing:
                    self._refreshing = True
                    break                       # this thread does the refresh
                if not self._ready.wait(
                        timeout=max(0.0, deadline - time.monotonic())):
                    self._refreshing = True     # previous refresher timed out
                    break

        status = None
        try:
            status = gather_status(self.data_dir)
        finally:
            with self._lock:
                self._refreshing = False
                if status is not None:
                    self._data = status
                    self._time = time.monotonic()
                self._ready.notify_all()
        return status


# HTTP server

class StatusHandler(http.server.BaseHTTPRequestHandler):
    """Routes GET requests to the dashboard, live view, API, and CSV downloads."""

    # HTTP/1.0 allows streamed tar.gz to signal EOF by closing the socket.
    protocol_version = "HTTP/1.0"
    timeout = REQUEST_TIMEOUT_S

    # Client-caused errors routed to debug logging instead of warning.
    _CLIENT_FAULTS = ("Request timed out",)

    def log_message(self, fmt, *args):
        log.debug("%s %s", self.address_string(), fmt % args)

    def log_error(self, fmt, *args):
        theirs = (getattr(self, "_client_error", False)
                  or fmt.startswith(self._CLIENT_FAULTS))
        if theirs:
            log.debug("%s %s", self.address_string(), fmt % args)
        else:
            log.warning("%s %s", self.address_string(), fmt % args)

    def send_error(self, code, message=None, explain=None):
        """Log 4xx at debug level to avoid journal churn; warn on 5xx."""
        self._client_error = 400 <= code < 500
        try:
            http.server.BaseHTTPRequestHandler.send_error(
                self, code, message, explain)
        finally:
            self._client_error = False

    def _strip_prefix(self, path):
        """Strip LINK_PREFIX from *path*, or return None if outside the prefix."""
        if not LINK_PREFIX:
            return path
        if path == LINK_PREFIX:
            return "/"
        if path.startswith(LINK_PREFIX + "/"):
            return path[len(LINK_PREFIX):]
        return None

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        path = self._strip_prefix(path)
        if path is None:
            self.send_error(404)
            return
        try:
            if path == "/":
                self._serve_dashboard()
            elif path in ("/data", "/data/"):
                self._serve_file_listing()
            elif path.startswith("/data/"):
                self._serve_data_file(path[len("/data/"):])
            elif path == "/api/status":
                self._serve_json()
            elif path == "/api/live":
                self._serve_live_data()
            elif path == "/live":
                self._serve_live_page()
            elif path == "/download-all":
                self._serve_tar()
            elif path == "/favicon.ico":
                self._serve_favicon()
            else:
                self.send_error(404)
        except Exception:
            log.exception("unhandled error serving %s", path)
            try:
                self.send_error(500)
            except Exception:
                pass

    # Response helpers

    def _allow_slow_transfer(self):
        """Raise socket timeout for bulk CSV/tar downloads (safe under HTTP/1.0)."""
        try:
            self.connection.settimeout(BULK_TRANSFER_TIMEOUT_S)
        except (OSError, AttributeError):
            pass

    def _send_html(self, content, code=200):
        body = content.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    # Handlers

    def _serve_favicon(self):
        self.send_response(204)
        self.end_headers()

    def _serve_dashboard(self):
        status = self.server.cache.get()
        self._send_html(render_dashboard(status))

    def _serve_file_listing(self):
        status = self.server.cache.get()
        self._send_html(render_file_listing(status.get("files", [])))

    def _serve_data_file(self, raw_name):
        filename = os.path.basename(_url_unquote(raw_name))
        if not filename or "\x00" in filename:
            self.send_error(400, "Invalid filename")
            return
        # Restrict downloads to .csv files directly inside data_dir.
        if not filename.endswith(".csv"):
            self.send_error(404, "File not found")
            return
        path = os.path.join(self.server.data_dir, filename)
        root = os.path.realpath(self.server.data_dir)
        if not os.path.realpath(path).startswith(root + os.sep):
            self.send_error(404, "File not found")
            return
        if not os.path.isfile(path):
            self.send_error(404, "File not found")
            return
        try:
            size = os.path.getsize(path)
        except OSError:
            self.send_error(500, "Cannot stat file")
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/csv")
        self.send_header("Content-Length", str(size))
        self.send_header("Content-Disposition",
                         'attachment; filename="%s"' % filename)
        self.end_headers()
        self._allow_slow_transfer()
        try:
            with open(path, "rb") as fh:
                while True:
                    chunk = fh.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        except (IOError, OSError):
            pass  # client disconnected mid-transfer

    def _serve_json(self):
        status = self.server.cache.get()
        payload = dict(status)
        level, reasons = health_report(status)
        alarm_level, alarm_reasons = health_report(status, ignore_thermo=True)
        payload["health"] = {
            "level": level,
            "reasons": reasons,
            "alarm_level": alarm_level,
            "alarm_reasons": alarm_reasons,
            "data_age_s": data_age_s(status),
            "status_age_s": status_age_s(status),
        }
        body = json.dumps(payload, indent=2, default=str).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


    def _serve_live_page(self):
        self._send_html(render_live_page())

    def _serve_live_data(self):
        body = live_text(self.server.data_dir).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _serve_tar(self):

        files = get_data_files(self.server.data_dir)
        if not files:
            self._send_html(_page(
                "No Data",
                '<p>No data files to download.</p>'
                '<p><a href="%s">&larr; Back</a></p>' % _link("/")))
            return
        stamp = datetime.datetime.utcnow().strftime("%Y%m%d_%H%M%SZ")
        self.send_response(200)
        self.send_header("Content-Type", "application/gzip")
        self.send_header(
            "Content-Disposition",
            'attachment; filename="trisonica-data-%s.tar.gz"' % stamp)
        # Streaming response: HTTP/1.0 signals EOF on close.
        self.end_headers()
        self._allow_slow_transfer()
        try:
            with tarfile.open(fileobj=self.wfile, mode="w|gz") as tar:
                for entry in files:
                    path = os.path.join(self.server.data_dir, entry["name"])
                    if os.path.isfile(path):
                        tar.add(path, arcname=entry["name"])
        except (IOError, OSError):
            pass  # client disconnected mid-transfer


class StatusHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    """Threaded HTTP server with a cap on concurrent in-flight requests."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, data_dir):
        self.data_dir = data_dir
        self.cache = StatusCache(data_dir)
        self._active = 0
        self._active_lock = threading.Lock()
        self.refused = 0
        http.server.HTTPServer.__init__(self, addr, StatusHandler)

    _BUSY_BODY = b"Too many connections in flight; try again shortly.\n"
    _BUSY_RESPONSE = (b"HTTP/1.0 503 Service Unavailable\r\n"
                      b"Content-Type: text/plain; charset=utf-8\r\n"
                      b"Content-Length: " + str(len(_BUSY_BODY)).encode() +
                      b"\r\nConnection: close\r\n\r\n" + _BUSY_BODY)

    def process_request(self, request, client_address):
        with self._active_lock:
            over = self._active >= MAX_CONCURRENT_REQUESTS
            if over:
                self.refused += 1
                refusal = self.refused
            else:
                self._active += 1
        if not over:
            try:
                socketserver.ThreadingMixIn.process_request(
                    self, request, client_address)
            except Exception:
                # Release slot if worker thread creation failed.
                with self._active_lock:
                    self._active -= 1
                raise
            return
        # Reply 503 inline without spawning another thread.
        if refusal in (1, 10, 100, 1000, 10000):
            log.warning("refused a connection: %d already in flight "
                        "(refusal %d). Something is opening far more "
                        "connections than this dashboard is read by.",
                        MAX_CONCURRENT_REQUESTS, refusal)
        try:
            request.sendall(self._BUSY_RESPONSE)
        except OSError:
            pass
        self.shutdown_request(request)

    def process_request_thread(self, request, client_address):
        try:
            socketserver.ThreadingMixIn.process_request_thread(
                self, request, client_address)
        finally:
            with self._active_lock:
                self._active -= 1


# Entry point

def setup_logging(verbose):
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    for h in list(root.handlers):
        root.removeHandler(h)
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    root.addHandler(handler)


def main():
    parser = argparse.ArgumentParser(
        description="TriSonica status dashboard and data file server")
    parser.add_argument("--data-dir", default=DEFAULT_DATA_DIR,
                        help="path to the CSV data directory "
                             "(default: %(default)s)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT,
                        help="HTTP port (default: %(default)s)")
    parser.add_argument("--bind", default=DEFAULT_BIND,
                        help="address to bind to (default: %(default)s)")
    parser.add_argument("--config", default=DEFAULT_CONFIG,
                        help="file holding PUBLIC_PREFIX (default: "
                             "%(default)s)")
    parser.add_argument("--public-prefix",
                        help="serve everything below this path segment and "
                             "404 outside it; overrides the config file")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()

    setup_logging(args.verbose)

    global LINK_PREFIX, ARCHIVE_URL
    config = read_config(args.config)
    raw_prefix = args.public_prefix
    if raw_prefix is None:
        raw_prefix = config.get("PUBLIC_PREFIX", "")
    try:
        LINK_PREFIX = normalize_prefix(raw_prefix)
        ARCHIVE_URL = normalize_archive_url(config.get("ARCHIVE_URL", ""))
    except ValueError as exc:
        log.error("%s", exc)
        return 1

    try:
        server = StatusHTTPServer((args.bind, args.port), args.data_dir)
    except OSError as exc:
        log.error("cannot start: %s", exc)
        return 1

    log.info("status server started on %s:%d", args.bind, args.port)
    log.info("serving data from %s", args.data_dir)
    if LINK_PREFIX:
        log.info("public prefix active: everything is served below %s/ and "
                 "any other path returns 404", LINK_PREFIX)
    else:
        log.info("no public prefix: serving at the root (LAN/Tailscale only "
                 "- do not expose this to the internet)")

    def handle_signal(signum, frame):
        log.info("shutting down")
        threading.Thread(target=server.shutdown).start()

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    try:
        server.serve_forever()
    finally:
        server.server_close()
        log.info("stopped")

    return 0


if __name__ == "__main__":
    sys.exit(main() or 0)
