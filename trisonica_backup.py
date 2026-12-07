#!/usr/bin/env python3
"""Off-site pull collector for TriSonica field logger recordings.

Runs on the collector host (not the Pi) and pulls CSV files over SSH using a
read-only rsync key (see trisonica-backup-shell). Never passes --delete so
files removed from the Pi stay in the archive.

Configure /etc/trisonica-backup.conf on the collector:

    REMOTE=pi@<station-tailscale-ip-or-host>
    DEST=/path/to/your/archive
    SSH_KEY=/home/<you>/.ssh/id_ed25519

Prefer the station's Tailscale IP over MagicDNS so backups do not depend on
DNS. Stdlib only.
"""

import argparse
import errno
import fcntl
import json
import logging
import os
import shlex
import socket
import subprocess
import sys
import time

DEFAULT_CONFIG = "/etc/trisonica-backup.conf"

# Lock file in the archive root (not /tmp, since the unit uses PrivateTmp=true)
# so scheduled and manual runs never overlap.
LOCK_NAME = ".backup.lock"

# rsync exit codes indicating an offline/unreachable host (not a backup error).
UNREACHABLE_EXITS = (30, 35, 255)

# Placeholder defaults; real values live in /etc/trisonica-backup.conf.
DEFAULT_REMOTE = "pi@station.example"
DEFAULT_DEST = "/srv/trisonica"

# Relative to the rrsync root (/home/pi).
DEFAULT_SOURCE = "trisonica-data"
DEFAULT_SUBDIR = "data"

STATUS_FILE = "backup-status.json"

# Allow long initial syncs; --partial-dir preserves progress on timeout.
DEFAULT_TIMEOUT_S = 6 * 3600

# Transfer rate limit in KB/s. Limits SD card read load during initial pulls
# or LAN syncs (ionice is a no-op under mq-deadline on the Pi).
DEFAULT_BWLIMIT_KBPS = 2000

log = logging.getLogger("trisonica-backup")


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


def build_rsync_command(remote, source, dest_dir, ssh_key, checksum=False,
                        bwlimit=DEFAULT_BWLIMIT_KBPS):
    """Build the rsync command list.

    Uses -rlt (not -a, to avoid copying Pi uid/gid), -z for CSV compression,
    --partial-dir for resumable transfers, optional --checksum for audits, and
    never passes --delete.
    """
    ssh_cmd = [
        "ssh",
        "-i", os.path.expanduser(ssh_key),
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=20",
        "-o", "ServerAliveInterval=15",
        "-o", "ServerAliveCountMax=4",
    ]
    cmd = [
        "rsync",
        "-rlt",
        "-z",
        "--partial-dir=.rsync-partial",
        "--stats",
        "--human-readable",
        "-e", " ".join(shlex.quote(part) for part in ssh_cmd),
    ]
    if bwlimit:
        cmd.append("--bwlimit=%d" % bwlimit)
    if checksum:
        cmd.append("--checksum")
    cmd.append("%s:%s/" % (remote, source.rstrip("/")))
    cmd.append(dest_dir.rstrip("/") + "/")
    return cmd


def parse_stats(output):
    """Pull the few numbers worth keeping out of rsync --stats."""
    stats = {}
    for line in output.splitlines():
        line = line.strip()
        if line.startswith("Number of regular files transferred:"):
            stats["files_transferred"] = _int_after(line)
        elif line.startswith("Number of files:"):
            stats["files_total"] = _int_after(line)
        elif line.startswith("Total transferred file size:"):
            stats["transferred"] = line.split(":", 1)[1].strip()
        elif line.startswith("Total file size:"):
            stats["archive_size"] = line.split(":", 1)[1].strip()
    return stats


def _int_after(line):
    """First integer after the colon, commas stripped. None if absent."""
    try:
        return int(line.split(":", 1)[1].strip().split()[0].replace(",", ""))
    except (IndexError, ValueError):
        return None


def summarize_dest(dest_dir):
    """Count CSV files and total bytes currently present in *dest_dir*."""
    newest_name, newest_mtime, count, total = None, 0.0, 0, 0
    try:
        for name in os.listdir(dest_dir):
            path = os.path.join(dest_dir, name)
            if not name.endswith(".csv") or not os.path.isfile(path):
                continue
            stat = os.stat(path)
            count += 1
            total += stat.st_size
            if stat.st_mtime > newest_mtime:
                newest_mtime, newest_name = stat.st_mtime, name
    except (IOError, OSError) as exc:
        log.warning("cannot inspect %s (%s)", dest_dir, exc)
    return {
        "files": count,
        "bytes": total,
        "newest_file": newest_name,
        "newest_mtime": newest_mtime or None,
    }


def read_status(dest_root):
    """Previous outcome, or {} if there is none to read."""
    try:
        with open(os.path.join(dest_root, STATUS_FILE)) as fh:
            return json.load(fh)
    except (IOError, OSError, ValueError):
        return {}


def write_status(dest_root, payload):
    """Atomically write backup-status.json in *dest_root*."""
    path = os.path.join(dest_root, STATUS_FILE)
    tmp = path + ".tmp"
    try:
        os.makedirs(dest_root, exist_ok=True)
        with open(tmp, "w") as fh:
            json.dump(payload, fh, indent=1, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, path)
    except (IOError, OSError) as exc:
        log.warning("cannot write %s (%s)", path, exc)


def acquire_lock(dest_root):
    """Take the run lock, or return None if another run holds it.

    The handle is returned and must stay referenced for the lifetime of the
    run: closing it, including by garbage collection, releases the lock.
    """
    path = os.path.join(dest_root, LOCK_NAME)
    try:
        os.makedirs(dest_root, exist_ok=True)
        handle = open(path, "w")
    except (IOError, OSError) as exc:
        log.warning("cannot open lock file %s (%s) - continuing unlocked",
                    path, exc)
        return None
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (IOError, OSError) as exc:
        if exc.errno in (errno.EACCES, errno.EAGAIN):
            handle.close()
            return None
        raise
    return handle


def run_backup(remote, source, dest_root, subdir, ssh_key,
               checksum=False, timeout=DEFAULT_TIMEOUT_S, dry_run=False,
               bwlimit=DEFAULT_BWLIMIT_KBPS):
    """Pull once. Returns (outcome, status_dict)."""
    dest_dir = os.path.join(dest_root, subdir)
    cmd = build_rsync_command(remote, source, dest_dir, ssh_key, checksum,
                              bwlimit)

    if dry_run:
        print(" ".join(shlex.quote(part) for part in cmd))
        return True, {}

    try:
        os.makedirs(dest_dir, exist_ok=True)
    except (IOError, OSError) as exc:
        log.error("cannot create %s (%s)", dest_dir, exc)
        return False, {"error": str(exc)}

    started = time.time()
    log.info("pulling %s:%s -> %s", remote, source, dest_dir)
    try:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, timeout=timeout)
        output = proc.stdout.decode("utf-8", "replace")
        code = proc.returncode
    except subprocess.TimeoutExpired:
        log.error("rsync exceeded %d s and was killed; partial progress is "
                  "kept and the next run resumes it", timeout)
        output, code = "", -1
    except (IOError, OSError) as exc:
        log.error("cannot run rsync (%s)", exc)
        output, code = str(exc), -1

    elapsed = time.time() - started
    if code == 0:
        outcome = "ok"
    elif code in UNREACHABLE_EXITS:
        outcome = "unreachable"
    else:
        outcome = "failed"

    status = {
        "outcome": outcome,
        "ok": outcome == "ok",
        "rsync_exit": code,
        "started_utc": time.strftime("%Y-%m-%d %H:%M:%S UTC",
                                     time.gmtime(started)),
        "finished_epoch": time.time(),
        "duration_s": round(elapsed, 1),
        "remote": remote,
        "source": source,
        "dest": dest_dir,
        "checksum_pass": bool(checksum),
        "bwlimit_kbps": bwlimit or 0,
        "collector": socket.gethostname(),
    }
    status.update(parse_stats(output))
    status["archive"] = summarize_dest(dest_dir)

    if outcome == "ok":
        log.info("ok in %.0f s: %s file(s) transferred, archive now %d file(s)",
                 elapsed, status.get("files_transferred", "?"),
                 status["archive"]["files"])
    elif outcome == "unreachable":
        log.warning("station not reachable (rsync exit %s) - archive is "
                    "intact but no longer current; will retry", code)
    else:
        log.error("rsync failed (exit %s) after %.0f s", code, elapsed)
        for line in output.strip().splitlines()[-8:]:
            log.error("  %s", line)
        status["error_tail"] = output.strip().splitlines()[-8:]

    return outcome, status


def main():
    parser = argparse.ArgumentParser(
        description="Pull the TriSonica station's recordings to this machine")
    parser.add_argument("--config", default=DEFAULT_CONFIG,
                        help="file holding overrides (default: %(default)s)")
    parser.add_argument("--remote", help="user@host of the station")
    parser.add_argument("--source",
                        help="path on the station, relative to the rrsync "
                             "root (default: %s)" % DEFAULT_SOURCE)
    parser.add_argument("--dest", help="archive root on this machine")
    parser.add_argument("--subdir",
                        help="subdirectory of --dest to fill (default: %s)"
                             % DEFAULT_SUBDIR)
    parser.add_argument("--ssh-key", help="private key for the backup account")
    parser.add_argument("--checksum", action="store_true",
                        help="re-verify every byte instead of trusting "
                             "size+mtime (slow; monthly audit)")
    parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_S,
                        help="seconds before rsync is killed")
    parser.add_argument("--bwlimit", type=int, default=DEFAULT_BWLIMIT_KBPS,
                        help="KB/s ceiling on the transfer; 0 disables "
                             "(default: %(default)s)")
    parser.add_argument("--dry-run", action="store_true",
                        help="print the rsync command and stop")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)

    config = read_config(args.config)
    remote = args.remote or config.get("REMOTE", DEFAULT_REMOTE)
    source = args.source or config.get("SOURCE", DEFAULT_SOURCE)
    dest_root = args.dest or config.get("DEST", DEFAULT_DEST)
    subdir = args.subdir or config.get("SUBDIR", DEFAULT_SUBDIR)
    ssh_key = args.ssh_key or config.get("SSH_KEY", "~/.ssh/id_ed25519")

    if args.dry_run:
        run_backup(remote, source, dest_root, subdir, ssh_key,
                   checksum=args.checksum, timeout=args.timeout,
                   dry_run=True, bwlimit=args.bwlimit)
        return 0

    lock = acquire_lock(dest_root)
    if lock is None:
        log.info("another run holds the lock - skipping this one")
        return 0

    previous = read_status(dest_root)
    outcome, status = run_backup(remote, source, dest_root, subdir, ssh_key,
                                 checksum=args.checksum, timeout=args.timeout,
                                 bwlimit=args.bwlimit)

    # Carry last_success_epoch forward across failures to track archive age.
    if outcome == "ok":
        status["last_success_epoch"] = status["finished_epoch"]
    else:
        status["last_success_epoch"] = previous.get("last_success_epoch")
    stale = status["last_success_epoch"]
    if stale:
        status["stale_hours"] = round((time.time() - stale) / 3600.0, 2)

    write_status(dest_root, status)
    lock.close()

    # Exit 0 on "unreachable" so systemd waits for the next timer instead of restarting.
    return 1 if outcome == "failed" else 0


if __name__ == "__main__":
    sys.exit(main() or 0)
