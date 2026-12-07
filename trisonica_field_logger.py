#!/usr/bin/env python3
"""Unattended field datalogger for the LI-COR LI-550 TriSonica Mini.

Runs on a Raspberry Pi 3B+ under systemd: waits for the anemometer, logs
10 Hz CSV files with time-source provenance (gps/ntp/freerun), per-row data
quality flags, periodic fsync, and status output on the green ACT LED.

Targets Python 3.7 (Raspbian Buster).
"""

import argparse
import csv
import datetime
import errno
import glob
import json
import logging
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from collections import deque

try:
    import serial
except ImportError:
    sys.stderr.write("pyserial is required: sudo apt install python3-serial\n")
    raise

# Configuration defaults
# Use time.monotonic() for all intervals (not time.time()) so GPS/NTP clock
# steps never break fsync, rotation, disk checks, or timeouts. Wall-clock UTC
# is only used for row timestamps and file names.

BAUD_RATE = 115200
DEVICE_SCAN_INTERVAL_S = 3.0      # serial port scan interval
SERIAL_READ_TIMEOUT_S = 2.0
STALE_DATA_TIMEOUT_S = 10.0       # reconnect if no bytes arrive for this long
# Bytes arriving without parseable rows (e.g. config menu or wrong baud rate).
NO_PARSE_TIMEOUT_S = 15.0
FSYNC_INTERVAL_S = 5.0            # max data window at risk on power loss
STATUS_LOG_INTERVAL_S = 300.0     # periodic status summary interval
FILE_ROTATE_HOURS = 6             # CSV file rotation interval

# Stop writing with headroom left so the OS stays writable; never delete data.
MIN_FREE_MB = 150
DISK_CHECK_INTERVAL_S = 60
MB_PER_DAY = 122.0                # ~149 bytes/row at 10 Hz
LOW_SPACE_WARN_MB = MB_PER_DAY * 7
LOW_SPACE_WARN_INTERVAL_S = 3600.0
HEADER_DISCOVERY_ROWS = 20        # rows buffered to detect sensor columns
GPS_STALE_S = 30.0                # ignore GPS fixes older than this
TIME_SOURCE_REFRESH_S = 30.0      # chrony poll interval

# TriSonica missing-value sentinel range (-99.40 .. -99.63 observed).
SENTINEL_LOW = -100.0
SENTINEL_HIGH = -99.0

# Physical bounds for plausibility checks (separate from -99.x sentinels).
PLAUSIBLE = {
    "S":  (0.0, 60.0),      # 3D wind speed, m/s
    "S2": (0.0, 60.0),      # 2D wind speed, m/s
    "D":  (0.0, 360.0),     # direction, deg
    "U":  (-60.0, 60.0),    # component, m/s
    "V":  (-60.0, 60.0),
    "W":  (-60.0, 60.0),
    "T":  (-45.0, 65.0),    # sonic temperature, C
    "H":  (0.0, 100.0),     # humidity, %
    "P":  (800.0, 1100.0),  # pressure, hPa
    "PI": (-180.0, 180.0),  # pitch, deg
    "RO": (-180.0, 180.0),  # roll, deg
    "MD": (0.0, 360.0),     # magnetic direction, deg
    "TD": (0.0, 360.0),     # true direction, deg
}

# Max sample-to-sample step (at 10 Hz) before flagging :spike. Direction is
# omitted due to 360-degree wrap-around.
MAX_DELTA = {
    "S":  15.0,   # m/s per sample
    "S2": 15.0,
    "U":  15.0,
    "V":  15.0,
    "W":  15.0,
    "T":  5.0,    # C per sample
    "H":  5.0,    # % per sample
    "P":  2.0,    # hPa per sample
}

# Max age of the previous valid sample used for spike detection.
SPIKE_REFERENCE_MAX_AGE_S = 2.0

# Canonical sensor column order so CSV layouts stay consistent across restarts
# even if the first serial line is truncated. Extra fields are appended sorted.
CANONICAL_FIELDS = ("S", "S2", "D", "U", "V", "W", "T", "H", "P",
                    "PI", "RO", "MD", "TD")

# Fields whose failures count toward the BAD_DATA LED state.
CRITICAL_FIELDS = ("S", "T")

LED_PATH = "/sys/class/leds/led0"   # green ACT LED on Pi 3B+
LED_WRITE_FAILURES_BEFORE_WARNING = 10

# Marker written and touched by trisonica-usb-export.service during USB copy.
EXPORT_BUSY_MARKER = "/run/trisonica-export-busy"
EXPORT_BUSY_STALE_S = 60.0        # ignore stale markers left after a crash

WATCHDOG_PING_INTERVAL_S = 20.0   # keep well below systemd WatchdogSec

GPSD_MAX_BUFFER = 1 << 20         # 1 MiB cap on unterminated gpsd data
GPSD_UNREACHABLE_ATTEMPTS = 3     # failed connects before logging warning

# Cap serial readline() so a wedged bridge emitting bytes without '\n' cannot
# exhaust memory (normal TriSonica sentences are ~150 bytes).
MAX_LINE_BYTES = 4096

log = logging.getLogger("trisonica")


def sd_notify(message):
    """Send a datagram to systemd's NOTIFY_SOCKET. No-op outside systemd."""
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return False
    if addr.startswith("@"):          # abstract namespace socket
        addr = "\0" + addr[1:]
    sock = None
    try:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        sock.connect(addr)
        sock.sendall(message.encode("utf-8"))
        return True
    except (OSError, socket.error):
        return False
    finally:
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass


# Time provenance

class TimeSource(object):
    """Poll chrony to track whether system time is synced (gps, ntp, or freerun)."""

    GPS = "gps"
    NTP = "ntp"
    FREERUN = "freerun"

    _tool_warned = False

    def __init__(self):
        self._lock = threading.Lock()
        self._source = self.FREERUN
        self._synced = False
        self._stop = threading.Event()
        self._thread = None
        self.refresh()

    def _query_chrony(self):
        """Return (source, synced). Never raises."""
        try:
            out = subprocess.check_output(
                ["chronyc", "-n", "tracking"],
                stderr=subprocess.STDOUT, timeout=5,
            ).decode("utf-8", "replace")
        except OSError as exc:
            if not self._tool_warned:
                self._tool_warned = True
                log.warning("cannot run chronyc (%s) - time provenance will "
                            "report '%s' and the status LED will stay at two "
                            "flashes even if the clock is correct",
                            exc, self.FREERUN)
            return self.FREERUN, False
        except Exception:
            return self.FREERUN, False

        ref_id = ""
        leap = ""
        for line in out.splitlines():
            if line.startswith("Reference ID"):
                ref_id = line.split(":", 1)[1].strip()
            elif line.startswith("Leap status"):
                leap = line.split(":", 1)[1].strip()

        # chrony reports 'Not synchronised' as a leap status; an unsynchronised
        # chrony also reports reference id 00000000 (or 7F7F0101).
        synced = leap.lower().startswith("normal") and "00000000" not in ref_id
        if not synced:
            return self.FREERUN, False
        if "NMEA" in ref_id.upper() or "GPS" in ref_id.upper():
            return self.GPS, True
        return self.NTP, True

    def refresh(self):
        source, synced = self._query_chrony()
        with self._lock:
            if source != self._source or synced != self._synced:
                log.info("time source: %s -> %s (synced=%s)",
                         self._source, source, synced)
            self._source = source
            self._synced = synced

    def _run(self):
        while not self._stop.wait(TIME_SOURCE_REFRESH_S):
            self.refresh()

    def start(self):
        self._thread = threading.Thread(target=self._run, name="timesource")
        self._thread.daemon = True
        self._thread.start()

    def stop(self):
        self._stop.set()

    @property
    def state(self):
        with self._lock:
            return self._source, self._synced


# GPS

class GpsReader(object):
    """Stream position fixes from gpsd over TCP, reconnecting automatically."""

    _reach_failures = 0
    _unreachable_logged = False

    def __init__(self, host="127.0.0.1", port=2947):
        self.host = host
        self.port = port
        self._reach_failures = 0
        self._unreachable_logged = False
        self._lock = threading.Lock()
        self._fix = None          # dict, or None
        self._fix_time = 0.0
        self._sats_used = 0
        self._stop = threading.Event()
        self._thread = None
        self.connected = False

    def _handle(self, msg):
        if not isinstance(msg, dict):
            return
        cls = msg.get("class")
        if cls == "TPV":
            mode = msg.get("mode", 0)
            if mode >= 2:  # 2 = 2D fix, 3 = 3D fix
                with self._lock:
                    self._fix = {
                        "lat": msg.get("lat"),
                        "lon": msg.get("lon"),
                        "alt": msg.get("alt"),
                        "mode": mode,
                    }
                    self._fix_time = time.monotonic()
        elif cls == "SKY":
            sats = msg.get("satellites") or []
            used = sum(1 for s in sats
                       if isinstance(s, dict) and s.get("used"))
            with self._lock:
                self._sats_used = used

    def _run(self):
        while not self._stop.is_set():
            sock = None
            try:
                sock = socket.create_connection((self.host, self.port), timeout=5)
                sock.settimeout(5)
                sock.send(b'?WATCH={"enable":true,"json":true}\n')
                self.connected = True
                if self._unreachable_logged:
                    log.warning("gpsd is reachable again after %d failed "
                                "attempts", self._reach_failures)
                    self._unreachable_logged = False
                self._reach_failures = 0
                log.info("gpsd connected at %s:%d", self.host, self.port)
                buf = b""
                while not self._stop.is_set():
                    try:
                        chunk = sock.recv(4096)
                    except socket.timeout:
                        continue
                    if not chunk:
                        break
                    buf += chunk
                    if len(buf) > GPSD_MAX_BUFFER:
                        log.warning("gpsd buffer exceeded %d bytes without a "
                                    "newline; discarding", GPSD_MAX_BUFFER)
                        buf = b""
                        continue
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            self._handle(json.loads(line.decode("utf-8", "replace")))
                        except (ValueError, AttributeError):
                            continue
            except Exception as exc:
                if self.connected:
                    log.warning("gpsd connection lost: %s", exc)
                else:
                    self._reach_failures += 1
                    if (not self._unreachable_logged
                            and self._reach_failures >= GPSD_UNREACHABLE_ATTEMPTS):
                        self._unreachable_logged = True
                        log.warning(
                            "cannot reach gpsd at %s:%d after %d attempts "
                            "(%s). Position and offline time are unavailable, "
                            "and the status line will read 'unreachable' "
                            "rather than 'nofix' so the two are not confused. "
                            "Recording continues.",
                            self.host, self.port, self._reach_failures, exc)
            finally:
                self.connected = False
                if sock is not None:
                    try:
                        sock.close()
                    except Exception:
                        pass
            if not self._stop.is_set():
                self._stop.wait(5.0)

    def start(self):
        self._thread = threading.Thread(target=self._run, name="gpsd")
        self._thread.daemon = True
        self._thread.start()

    def stop(self):
        self._stop.set()

    def current(self):
        """Latest fix if it is fresh enough to attach to a sample, else None."""
        with self._lock:
            if self._fix is None:
                return None, self._sats_used
            if time.monotonic() - self._fix_time > GPS_STALE_S:
                return None, self._sats_used
            return dict(self._fix), self._sats_used


# LED status

class LedStatus(object):
    """Drive the Pi green ACT LED with countable blink patterns.

    Patterns:
        1 flash, pause    ready (logging, clock synced)
        2 flashes, pause  logging, clock not yet synced
        3 flashes, pause  waiting for anemometer
        rapid flicker     bad/unparseable data
        mostly on         SD card full
        even 1 Hz blink   USB export active
        off               service not running

    No-ops cleanly if sysfs LED controls are not writable.
    """

    READY = "ready"          # 1 blink
    NO_TIME = "no_time"      # 2 blinks
    WAITING = "waiting"      # 3 blinks
    BAD_DATA = "bad_data"    # rapid flicker
    DISK_FULL = "disk_full"  # mostly on
    EXPORTING = "exporting"  # 1 Hz 50/50 blink

    OK = READY               # backwards-compatible alias

    _write_failures = 0
    _write_failure_logged = False

    def __init__(self, path=LED_PATH, enabled=True):
        self.path = path
        self.enabled = enabled
        self._state = self.WAITING
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self._available = False
        if enabled:
            self._available = self._take_control()

    def _write(self, name, value):
        try:
            fh = open(os.path.join(self.path, name), "w")
            try:
                fh.write(str(value))
            finally:
                fh.close()
        except (IOError, OSError) as exc:
            self._write_failures += 1
            if (not self._write_failure_logged
                    and self._write_failures >= LED_WRITE_FAILURES_BEFORE_WARNING):
                self._write_failure_logged = True
                log.error("the status LED has stopped responding (%d failed "
                          "writes to %s: %s). It is the only interface in the "
                          "field and will now show nothing. Recording is "
                          "unaffected and continues.",
                          self._write_failures, self.path, exc)
            return False
        if self._write_failure_logged:
            log.warning("the status LED is responding again after %d failed "
                        "writes", self._write_failures)
        self._write_failures = 0
        self._write_failure_logged = False
        return True

    def _take_control(self):
        # The ACT LED normally follows SD-card activity; claim it for status.
        if not os.path.isdir(self.path):
            log.warning("LED path %s absent - status LED disabled", self.path)
            return False
        if not self._write("trigger", "none"):
            log.warning("cannot write %s/trigger - status LED disabled "
                        "(logging continues)", self.path)
            return False
        return True

    def set(self, state):
        with self._lock:
            if state != self._state:
                log.info("status: %s -> %s", self._state, state)
            self._state = state

    # Blink shape shared by the countable states: a short flash, a short gap
    # between flashes, and a long gap that separates one group from the next.
    _FLASH = 0.12
    _GAP = 0.22
    _PAUSE = 1.3

    def _burst(self, count):
        """N short flashes followed by a long pause, so N is countable."""
        steps = []
        for i in range(count):
            steps.append((1, self._FLASH))
            steps.append((0, self._GAP if i < count - 1 else self._PAUSE))
        return steps

    def _pattern(self, state):
        """Return a list of (brightness, duration_s) steps."""
        if state == self.READY:
            return self._burst(1)      # 1 blink  - everything good
        if state == self.NO_TIME:
            return self._burst(2)      # 2 blinks - timestamps not yet verified
        if state == self.WAITING:
            return self._burst(3)      # 3 blinks - anemometer not connected
        if state == self.BAD_DATA:
            return [(1, 0.06), (0, 0.10)]   # rapid flicker (mostly off)
        if state == self.EXPORTING:
            return [(1, 0.5), (0, 0.5)]     # even 1 Hz blink
        if state == self.DISK_FULL:
            return [(1, 1.5), (0, 0.4)]     # mostly on
        return self._burst(3)

    def _run(self):
        while not self._stop.is_set():
            with self._lock:
                state = self._state
            for level, duration in self._pattern(state):
                if self._stop.is_set():
                    break
                self._write("brightness", 255 if level else 0)
                self._stop.wait(duration)

    def start(self):
        if not self._available:
            return
        self._thread = threading.Thread(target=self._run, name="led")
        self._thread.daemon = True
        self._thread.start()

    def stop(self):
        self._stop.set()
        # Wait for the blink thread before restoring mmc0 trigger.
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        if self._available:
            self._write("brightness", 0)
            self._write("trigger", "mmc0")   # restore normal SD-activity role


# Parsing and validation

def parse_line(line):
    """Parse 'S -99.58,S2  00.00,D -000,...' into {'S': '-99.58', ...}.

    Requires short alphanumeric keys and numeric values so menu prompts or
    line noise return {}. Preserves raw value strings for CSV output.
    """
    out = {}
    for pair in line.split(","):
        pair = pair.strip()
        if not pair or " " not in pair:
            continue
        key, _, value = pair.partition(" ")
        key = key.strip()
        value = value.strip()
        if not key or not value:
            continue
        if len(key) > 4 or not key.isalnum():
            continue
        try:
            float(value)
        except ValueError:
            continue
        # Stored as the original string so the instrument's own formatting
        # (leading zeros, sign, decimal places) survives into the CSV.
        out[key] = value
    return out


class Validator(object):
    """Flag per-sample sentinel (:err), out-of-range (:impl), and spike (:spike) errors.

    Spikes are compared against the last accepted value so a glitch does not
    corrupt the reference for subsequent rows.
    """

    def __init__(self):
        self._last_good = {}     # key -> (value, monotonic timestamp)

    def reset(self):
        """Forget references - call after a reconnection or stream gap."""
        self._last_good = {}

    def check(self, parsed):
        """Return (flags, n_err, n_impl, n_spike, critical_bad)."""
        flags = []
        n_err = 0
        n_impl = 0
        n_spike = 0
        critical_bad = False
        now = time.monotonic()

        for key, raw in parsed.items():
            try:
                value = float(raw)
            except (TypeError, ValueError):
                continue

            # 1. Instrument-reported failure (its -99.x sentinel).
            if SENTINEL_LOW < value <= SENTINEL_HIGH:
                flags.append(key + ":err")
                n_err += 1
                if key in CRITICAL_FIELDS:
                    critical_bad = True
                continue

            # 2. Outside the instrument's physical measurement range.
            bounds = PLAUSIBLE.get(key)
            if bounds is not None and not (bounds[0] <= value <= bounds[1]):
                flags.append(key + ":impl")
                n_impl += 1
                if key in CRITICAL_FIELDS:
                    critical_bad = True
                continue

            # 3. Changed faster than physically possible.
            limit = MAX_DELTA.get(key)
            if limit is not None:
                previous = self._last_good.get(key)
                if previous is not None:
                    prev_value, prev_time = previous
                    fresh = (now - prev_time) <= SPIKE_REFERENCE_MAX_AGE_S
                    if fresh and abs(value - prev_value) > limit:
                        flags.append(key + ":spike")
                        n_spike += 1
                        if key in CRITICAL_FIELDS:
                            critical_bad = True
                        # Do not adopt a spike as the new reference.
                        continue

            self._last_good[key] = (value, now)

        return ";".join(flags), n_err, n_impl, n_spike, critical_bad


# Logger

class FieldLogger(object):

    # Default attributes so helper methods work even on instances built without __init__.
    data_dir = None
    csv_file = None
    csv_writer = None
    csv_path = None
    last_data = 0.0            # monotonic time of last serial bytes
    last_parsed = 0.0          # monotonic time of last valid row
    unparsed_lines = 0         # non-measurement serial lines received
    unparsed_at_last_status = 0
    recovery_failures = 0      # consecutive failed file-reopen attempts
    rows_at_last_status = 0
    last_low_space_warn = 0.0
    dropped_fields = 0         # values without a column in the current CSV
    files_unlinked = 0         # open CSV unlinked externally
    statvfs_failures = 0       # consecutive statvfs failures
    last_statvfs_error = None
    _stall_logged = False
    _dropped_logged = False
    _known_keys = None         # sensor column set for current CSV

    def __init__(self, args):
        self.args = args
        self.data_dir = os.path.abspath(args.data_dir)
        self.running = True

        self.time_source = TimeSource()
        self.gps = GpsReader() if args.gps else None
        self.led = LedStatus(enabled=args.led)
        self.validator = Validator()

        self.serial = None
        self.port_path = None

        self.csv_file = None
        self.csv_writer = None
        self.csv_path = None
        self.columns = None
        self.file_opened_at = 0.0
        self.last_fsync = 0.0

        self._pending = []          # rows buffered during schema discovery

        # (mtime, monotonic time we first saw it) for the export busy marker.
        self._export_mark = None

        # Health tracking. A rolling window drives the LED so a single glitch
        # does not raise an alarm but a broken instrument does.
        self.total_rows = 0
        self.total_bad = 0
        self.recent = deque(maxlen=300)   # ~30 s at 10 Hz
        self.session_start = time.monotonic()
        self.last_status_log = time.monotonic()

        self.last_watchdog = 0.0
        # Samples skipped because of an error we did not anticipate. Surfaced
        # in the periodic status line so a remote operator can see it.
        self.unexpected_errors = 0

        # Parse-liveness. Distinct from `recent`, which only ever sees samples
        # that already parsed: these two track whether anything parseable is
        # arriving at all.
        self.last_data = 0.0
        self.last_parsed = 0.0
        self.unparsed_lines = 0
        self.unparsed_at_last_status = 0
        self._stall_logged = False

        self.recovery_failures = 0
        self.rows_at_last_status = 0
        self.last_low_space_warn = 0.0

        self.files_unlinked = 0
        self.statvfs_failures = 0
        self.last_statvfs_error = None

        # Values the instrument sent that this file has no column for.
        self.dropped_fields = 0
        self._dropped_logged = False
        self._known_keys = None

        # Storage guard state.
        self.disk_full = False
        self.last_disk_check = 0.0
        self.rows_dropped = 0

    # Storage

    def ensure_data_dir(self):
        try:
            if not os.path.isdir(self.data_dir):
                os.makedirs(self.data_dir)
            probe = os.path.join(self.data_dir, ".write_test")
            fh = open(probe, "w")
            fh.write("ok")
            fh.close()
            os.remove(probe)
            return True
        except (IOError, OSError) as exc:
            log.error("data directory %s not writable: %s", self.data_dir, exc)
            return False

    def free_mb(self):
        try:
            st = os.statvfs(self.data_dir)
            return (st.f_bavail * st.f_frsize) / (1024.0 * 1024.0)
        except OSError as exc:
            self.last_statvfs_error = exc
            return -1.0

    def free_mb_text(self):
        """Format free space for logs, returning 'unknown' on statvfs error."""
        free = self.free_mb()
        return "unknown" if free < 0 else "%.0f MB" % free

    def unique_path(self, stamp):
        """Return a non-existing CSV path (handles identical pre-sync boot timestamps)."""
        base = os.path.join(self.data_dir, "TrisonicaData_" + stamp + "Z")
        candidate = base + ".csv"
        suffix = 1
        while os.path.exists(candidate):
            candidate = "%s_%02d.csv" % (base, suffix)
            suffix += 1
            if suffix > 99:      # pathological; fall back to a pid-tagged name
                candidate = "%s_pid%d.csv" % (base, os.getpid())
                break
        return candidate

    def open_file(self):
        self.close_file()
        stamp = datetime.datetime.utcnow().strftime("%Y-%m-%d_%H%M%S")
        self.csv_path = self.unique_path(stamp)
        # "x" not "w": refuse to truncate an existing file even if the
        # uniqueness check above were somehow raced.
        self.csv_file = open(self.csv_path, "x", newline="")
        self.csv_writer = csv.writer(self.csv_file)
        self.columns = None
        self._known_keys = None
        self._dropped_logged = False
        self._pending = []
        self.file_opened_at = time.monotonic()
        self.last_fsync = time.monotonic()
        log.info("logging to %s (%s free)", self.csv_path, self.free_mb_text())

    def close_file(self):
        if self.csv_file is None:
            return
        try:
            self.flush_pending()
            self.csv_file.flush()
            os.fsync(self.csv_file.fileno())
            self.csv_file.close()
            log.info("closed %s", self.csv_path)
        except (IOError, OSError) as exc:
            log.error("error closing data file: %s", exc)
        finally:
            self.csv_file = None
            self.csv_writer = None

    @staticmethod
    def order_sensor_keys(discovered):
        """Order known fields by CANONICAL_FIELDS, followed by unknown fields sorted."""
        found = set(discovered)
        ordered = [k for k in CANONICAL_FIELDS if k in found]
        extra = sorted(found - set(CANONICAL_FIELDS))
        return ordered + extra

    def build_columns(self, sensor_keys):
        """Fixed provenance columns first, sensor fields, then GPS."""
        cols = ["timestamp_utc", "time_source", "time_synced"]
        cols.extend(self.order_sensor_keys(sensor_keys))
        cols.extend(["flags", "n_err", "n_impl", "n_spike"])
        if self.gps is not None:
            cols.extend(["lat", "lon", "alt_m", "gps_mode", "gps_sats"])
        return cols

    # Number of fixed columns before and after the sensor block. Kept as
    # methods so _emit and build_columns can never drift out of step.
    N_PREFIX = 3

    def n_suffix(self):
        return 4 + (5 if self.gps is not None else 0)

    def flush_pending(self):
        """Write buffered discovery rows once the schema is known."""
        if not self._pending:
            return
        if self.columns is None:
            keys = []
            for _, parsed, _ in self._pending:
                for key in parsed:
                    if key not in keys:
                        keys.append(key)
            self.columns = self.build_columns(keys)
            self.csv_writer.writerow(self.columns)
            log.info("schema: %s", ",".join(self.columns))
        for row in self._pending:
            self._emit(row)
        self._pending = []

    def _emit(self, row):
        stamp, parsed, extra = row
        source, synced = extra["time"]
        values = [stamp, source, 1 if synced else 0]
        # Sensor columns sit between the fixed prefix and the fixed suffix.
        sensor_cols = self.columns[self.N_PREFIX:len(self.columns) - self.n_suffix()]
        # Warn if a field appears after the CSV header has already been written.
        if self._known_keys is None:
            self._known_keys = set(sensor_cols)
        unknown = [k for k in parsed if k not in self._known_keys]
        if unknown:
            self.dropped_fields += len(unknown)
            if not self._dropped_logged:
                self._dropped_logged = True
                log.warning("instrument sent field(s) %s that were absent "
                            "during schema discovery for this file; their "
                            "values are NOT being recorded. The next file "
                            "(rotation is every %d h) will include them.",
                            ",".join(sorted(unknown)), FILE_ROTATE_HOURS)
        for key in sensor_cols:
            values.append(parsed.get(key, ""))
        values.extend([extra["flags"], extra["n_err"],
                       extra["n_impl"], extra["n_spike"]])
        if self.gps is not None:
            fix = extra["fix"]
            if fix is None:
                values.extend(["", "", "", "", extra["sats"]])
            else:
                values.extend([
                    "%.7f" % fix["lat"] if fix.get("lat") is not None else "",
                    "%.7f" % fix["lon"] if fix.get("lon") is not None else "",
                    "%.2f" % fix["alt"] if fix.get("alt") is not None else "",
                    fix.get("mode", ""),
                    extra["sats"],
                ])
        self.csv_writer.writerow(values)

    def write_sample(self, parsed):
        now = datetime.datetime.utcnow()
        stamp = now.strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"
        flags, n_err, n_impl, n_spike, critical_bad = self.validator.check(parsed)

        fix, sats = (None, 0)
        if self.gps is not None:
            fix, sats = self.gps.current()

        extra = {
            "time": self.time_source.state,
            "flags": flags,
            "n_err": n_err,
            "n_impl": n_impl,
            "n_spike": n_spike,
            "fix": fix,
            "sats": sats,
        }
        row = (stamp, parsed, extra)

        self.total_rows += 1
        bad = 1 if critical_bad else 0
        self.total_bad += bad
        self.recent.append(bad)

        # Storage exhausted: keep reading the instrument and keep the process
        # alive (so it recovers by itself if space is freed), but write
        # nothing. Crashing here would produce a systemd restart loop.
        if self.disk_full:
            self.rows_dropped += 1
            return

        if self.columns is None:
            self._pending.append(row)
            if len(self._pending) >= HEADER_DISCOVERY_ROWS:
                self.flush_pending()
        else:
            self._emit(row)

        self.maybe_fsync()
        self.maybe_rotate()

    def maybe_fsync(self):
        now = time.monotonic()
        if now - self.last_fsync < FSYNC_INTERVAL_S:
            return
        if self.csv_file is None or self.csv_file.closed:
            return
        try:
            self.csv_file.flush()
            os.fsync(self.csv_file.fileno())
            self.last_fsync = now
        except (IOError, OSError, ValueError) as exc:
            log.error("fsync failed: %s", exc)

    def check_disk(self):
        """Pause writes below MIN_FREE_MB and resume once space returns (with 2x hysteresis)."""
        now = time.monotonic()
        if now - self.last_disk_check < DISK_CHECK_INTERVAL_S:
            return
        self.last_disk_check = now

        # Detect if the open CSV was deleted underneath us and reopen immediately.
        if (not self.disk_full and self.csv_file is not None
                and not self.csv_file.closed):
            try:
                unlinked = os.fstat(self.csv_file.fileno()).st_nlink == 0
            except (IOError, OSError, ValueError):
                # ValueError covers fileno() on an already-closed file.
                unlinked = False
            if unlinked:
                self.files_unlinked += 1
                log.error("the data file was deleted while it was being "
                          "written (%s). Everything recorded into it since "
                          "the deletion is gone. Opening a replacement.",
                          self.csv_path)
                if self.ensure_data_dir():
                    try:
                        self.open_file()
                    except (IOError, OSError) as exc:
                        log.error("could not open a replacement file (%s); "
                                  "pausing writes", exc)
                        self.disk_full = True
                else:
                    log.error("the data directory is gone and cannot be "
                              "recreated; pausing writes")
                    self.disk_full = True
                return

        free = self.free_mb()
        if free < 0:
            self.statvfs_failures += 1
            if self.statvfs_failures in (1, 10, 100, 1000):
                log.error("cannot read free space for %s (%s; failure %d). "
                          "The guard that stops writing before the card fills "
                          "is NOT running. Recording continues.",
                          self.data_dir, self.last_statvfs_error,
                          self.statvfs_failures)
            return
        if self.statvfs_failures:
            log.warning("free space is readable again after %d failed checks",
                        self.statvfs_failures)
            self.statvfs_failures = 0

        # Hourly low-space warning once less than ~7 days remain.
        if not self.disk_full and free < LOW_SPACE_WARN_MB:
            if (not self.last_low_space_warn or
                    now - self.last_low_space_warn >= LOW_SPACE_WARN_INTERVAL_S):
                self.last_low_space_warn = now
                days = free / MB_PER_DAY if MB_PER_DAY else 0
                log.warning("storage low: %.0f MB free (~%.1f days at 10 Hz)",
                            free, days)
        elif free >= LOW_SPACE_WARN_MB:
            self.last_low_space_warn = 0.0

        if not self.disk_full and free < MIN_FREE_MB:
            self.disk_full = True
            log.error("STORAGE FULL: %.0f MB free (< %d MB). Stopping writes "
                      "to protect existing data. Logger stays running; "
                      "free space or swap the card to resume.",
                      free, MIN_FREE_MB)
            try:
                self.close_file()               # flush and fsync what we have
            except Exception as exc:
                log.error("could not close data file cleanly: %s", exc)
        elif self.disk_full and free > MIN_FREE_MB * 2:
            # Open the new file before clearing disk_full so a read-only card
            # does not log false recoveries on every check.
            try:
                self.open_file()
            except (IOError, OSError) as exc:
                self.recovery_failures += 1
                if self.recovery_failures in (1, 10, 100, 1000):
                    log.error("%.0f MB free but a new data file cannot be "
                              "opened (%s) - the card is most likely "
                              "read-only; staying stopped (attempt %d)",
                              free, exc, self.recovery_failures)
                return
            self.disk_full = False
            self.recovery_failures = 0
            log.warning("storage recovered: %.0f MB free, resuming "
                        "(%d rows were dropped)", free, self.rows_dropped)

    def maybe_watchdog(self):
        """Tell systemd we are still making progress."""
        now = time.monotonic()
        if now - self.last_watchdog < WATCHDOG_PING_INTERVAL_S:
            return
        self.last_watchdog = now
        sd_notify("WATCHDOG=1")

    def maybe_rotate(self):
        if FILE_ROTATE_HOURS <= 0:
            return
        if time.monotonic() - self.file_opened_at >= FILE_ROTATE_HOURS * 3600.0:
            log.info("rotating data file after %d h", FILE_ROTATE_HOURS)
            # open_file() closes and flushes any buffered discovery rows first.
            self.open_file()

    # Serial device

    def find_port(self):
        """Find the anemometer serial device, preferring /dev/serial/by-id.

        Excludes GPS/u-blox devices and UART paths owned by gpsd.
        """
        if self.args.port != "auto":
            return self.args.port if os.path.exists(self.args.port) else None

        by_id = sorted(glob.glob("/dev/serial/by-id/*CP2102*"))
        if by_id:
            return by_id[0]
        by_id = sorted(glob.glob("/dev/serial/by-id/*"))
        for path in by_id:
            upper = path.upper()
            if "GPS" not in upper and "U-BLOX" not in upper:
                return path
        tty = sorted(glob.glob("/dev/ttyUSB*"))
        return tty[0] if tty else None

    def connect(self):
        path = self.find_port()
        if path is None:
            return False
        try:
            self.serial = serial.Serial(path, self.args.baud,
                                        timeout=SERIAL_READ_TIMEOUT_S)
            self.serial.reset_input_buffer()
            self.port_path = path
            self.last_data = time.monotonic()
            self.last_parsed = time.monotonic()
            self._stall_logged = False
            log.info("connected to %s at %d baud", path, self.args.baud)
            return True
        except (serial.SerialException, OSError) as exc:
            log.warning("cannot open %s: %s", path, exc)
            self.serial = None
            return False

    def disconnect(self):
        if self.serial is not None:
            try:
                self.serial.close()
            except Exception:
                pass
            self.serial = None
            self.port_path = None
        self.validator.reset()

    # Health and LED state

    def bad_rate(self):
        if not self.recent:
            return 0.0
        return float(sum(self.recent)) / len(self.recent)

    def note_parsed(self):
        """Record that a sample parsed: the instrument is producing data."""
        self.last_parsed = time.monotonic()
        if self._stall_logged:
            log.warning("instrument output is readable again after %d "
                        "unreadable lines - recording resumes",
                        self.unparsed_lines)
            self._stall_logged = False

    def note_unparsed(self):
        """Record bytes that arrived but were not a measurement sentence."""
        self.unparsed_lines += 1

    def data_stalled(self):
        """True when serial bytes are arriving but nothing parses for NO_PARSE_TIMEOUT_S.

        Requires recent bytes (last_data within STALE_DATA_TIMEOUT_S) so a slow
        fsync blocking the loop is not misreported as a baud/menu stall.
        """
        if self.serial is None or not self.last_parsed:
            return False
        now = time.monotonic()
        if not self.last_data or now - self.last_data > STALE_DATA_TIMEOUT_S:
            return False
        return (now - self.last_parsed) > NO_PARSE_TIMEOUT_S

    def export_busy(self):
        """True while EXPORT_BUSY_MARKER exists and its mtime was updated recently.

        Tracks staleness with time.monotonic() so a wall-clock step from GPS/NTP
        cannot falsely expire an active export.
        """
        try:
            mtime = os.path.getmtime(EXPORT_BUSY_MARKER)
        except OSError:
            self._export_mark = None
            return False
        now = time.monotonic()
        if self._export_mark is None or self._export_mark[0] != mtime:
            self._export_mark = (mtime, now)      # appeared or refreshed
            return True
        return (now - self._export_mark[1]) < EXPORT_BUSY_STALE_S

    def update_led(self):
        """Select the highest-priority LED state."""
        if self.export_busy():
            self.led.set(LedStatus.EXPORTING)
            return
        if self.disk_full:
            self.led.set(LedStatus.DISK_FULL)
            return
        if self.serial is None:
            self.led.set(LedStatus.WAITING)
            return
        stalled = self.data_stalled()
        if stalled and not self._stall_logged:
            self._stall_logged = True
            log.error("connected to %s but nothing parseable for %.0fs "
                      "(%d unreadable lines) - NOTHING IS BEING RECORDED. "
                      "Check the baud rate and that the instrument is not "
                      "sitting in its configuration menu.",
                      self.port_path, NO_PARSE_TIMEOUT_S, self.unparsed_lines)
        if self.bad_rate() > 0.5 or stalled:
            self.led.set(LedStatus.BAD_DATA)
            return
        _source, synced = self.time_source.state
        if not synced:
            self.led.set(LedStatus.NO_TIME)
            return
        self.led.set(LedStatus.READY)

    def log_status(self):
        now = time.monotonic()
        interval = now - self.last_status_log
        if interval < STATUS_LOG_INTERVAL_S:
            return
        self.last_status_log = now
        # Sample rate over the last status interval (not lifetime average).
        rows_since = self.total_rows - self.rows_at_last_status
        self.rows_at_last_status = self.total_rows
        rate = rows_since / interval if interval > 0 else 0.0
        source, synced = self.time_source.state
        pct = (100.0 * self.total_bad / self.total_rows) if self.total_rows else 0.0
        fix, sats = (None, 0)
        if self.gps is not None:
            fix, sats = self.gps.current()
        if self.gps is None:
            gps_state = "off"
        elif fix:
            gps_state = "fix"
        elif self.gps.connected:
            gps_state = "nofix"
        else:
            gps_state = "unreachable"
        if self.disk_full:
            log.error("status: STORAGE FULL - %d rows dropped, %s free",
                      self.rows_dropped, self.free_mb_text())
        if self.unexpected_errors:
            log.warning("status: %d samples skipped by unexpected errors",
                        self.unexpected_errors)
        # Warn only on newly unparsed lines since the previous status tick.
        new_unparsed = self.unparsed_lines - self.unparsed_at_last_status
        if new_unparsed > 0:
            log.warning("status: %d line(s) arrived that were not "
                        "measurements (%d since this instrument connected)",
                        new_unparsed, self.unparsed_lines)
        self.unparsed_at_last_status = self.unparsed_lines
        if self.dropped_fields:
            log.warning("status: %d field values dropped for want of a column "
                        "in this file", self.dropped_fields)
        if self.files_unlinked:
            log.warning("status: %d data file(s) were deleted while being "
                        "written", self.files_unlinked)
        log.info("status: %d rows, %.2f Hz now, %.2f%% bad, "
                 "time=%s(synced=%s), gps=%s sats=%d, %s free",
                 self.total_rows, rate, pct, source, synced,
                 gps_state, sats, self.free_mb_text())

    # Main loop

    def run(self):
        if not self.ensure_data_dir():
            return 1

        self.time_source.start()
        if self.gps is not None:
            self.gps.start()
        self.led.start()
        try:
            self.open_file()
        except (IOError, OSError) as exc:
            # Start in disk_full state so LED alarm stays visible and check_disk can recover.
            log.error("cannot open a data file at startup (%s) - "
                      "starting in storage-alarm state", exc)
            self.disk_full = True

        log.info("field logger started (pid %d)", os.getpid())
        if sd_notify("READY=1"):
            log.info("systemd watchdog active (ping every %.0fs)",
                     WATCHDOG_PING_INTERVAL_S)
        self.last_data = time.monotonic()
        last_scan = 0.0

        while self.running:
            if self.serial is None:
                now = time.monotonic()
                if now - last_scan >= DEVICE_SCAN_INTERVAL_S:
                    last_scan = now
                    if not self.connect():
                        log.debug("anemometer not present, waiting")
                # Keep disk recovery, watchdog, LED, and status active while waiting.
                self.check_disk()
                self.maybe_watchdog()
                self.update_led()
                self.log_status()
                time.sleep(0.5)
                continue

            try:
                raw = self.serial.readline(MAX_LINE_BYTES)
            except (serial.SerialException, OSError) as exc:
                log.warning("serial read failed (%s) - reconnecting", exc)
                self.disconnect()
                self.update_led()
                continue

            if raw:
                self.last_data = time.monotonic()
                line = raw.decode("ascii", "replace").strip()
                parsed = parse_line(line)
                if len(parsed) >= 3:
                    self.note_parsed()
                    try:
                        self.write_sample(parsed)
                    except (IOError, OSError) as exc:
                        err = getattr(exc, "errno", None)
                        if err == errno.EROFS:
                            if not self.disk_full:
                                log.error("FILESYSTEM IS READ-ONLY (EROFS) - "
                                          "the SD card has likely developed "
                                          "errors. Writes stopped; existing "
                                          "data preserved. Check dmesg and "
                                          "fsck the card.")
                                self.disk_full = True
                                try:
                                    self.close_file()
                                except Exception:
                                    pass
                        elif err == errno.ENOSPC:
                            if not self.disk_full:
                                log.error("STORAGE FULL (ENOSPC) - stopping "
                                          "writes, logger stays running")
                                self.disk_full = True
                                try:
                                    self.close_file()
                                except Exception:
                                    pass
                        else:
                            log.error("write failed: %s - starting a new file",
                                      exc)
                            try:
                                self.open_file()
                            except (IOError, OSError) as exc2:
                                log.error("cannot open a replacement file "
                                          "(%s); pausing writes", exc2)
                                self.disk_full = True
                    except Exception:
                        # Skip unexpected per-sample errors instead of crashing the service.
                        self.unexpected_errors += 1
                        if self.unexpected_errors in (1, 10, 100, 1000):
                            log.exception(
                                "unexpected error writing a sample "
                                "(occurrence %d) - skipping it and continuing",
                                self.unexpected_errors)
                else:
                    self.note_unparsed()
            elif time.monotonic() - self.last_data > STALE_DATA_TIMEOUT_S:
                log.warning("no data for %.0fs - reconnecting",
                            STALE_DATA_TIMEOUT_S)
                self.disconnect()

            self.check_disk()
            self.maybe_watchdog()
            self.update_led()
            self.log_status()

        return 0

    def shutdown(self):
        log.info("shutting down")
        sd_notify("STOPPING=1")
        self.running = False
        self.disconnect()
        self.close_file()
        self.led.stop()
        self.time_source.stop()
        if self.gps is not None:
            self.gps.stop()
        elapsed = time.monotonic() - self.session_start
        log.info("session: %d rows in %s, %d flagged",
                 self.total_rows,
                 str(datetime.timedelta(seconds=int(elapsed))),
                 self.total_bad)


def setup_logging(verbose):
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    for handler in list(root.handlers):
        root.removeHandler(handler)
    stream = logging.StreamHandler(sys.stdout)
    stream.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    root.addHandler(stream)


def main():
    parser = argparse.ArgumentParser(
        description="Unattended TriSonica field datalogger")
    parser.add_argument("--data-dir", default="/home/pi/trisonica-data",
                        help="where CSV files are written")
    parser.add_argument("--port", default="auto",
                        help="serial port, or 'auto' to detect")
    parser.add_argument("--baud", type=int, default=BAUD_RATE)
    parser.add_argument("--no-gps", dest="gps", action="store_false",
                        default=True, help="do not read position from gpsd")
    parser.add_argument("--no-led", dest="led", action="store_false",
                        default=True, help="do not drive the status LED")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()

    setup_logging(args.verbose)
    logger = FieldLogger(args)

    def handle_signal(signum, frame):
        # Only set the flag; all teardown happens on the main thread so the
        # file is closed and fsync'd exactly once.
        logger.running = False

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    try:
        return logger.run()
    finally:
        logger.shutdown()


if __name__ == "__main__":
    sys.exit(main())
