#!/usr/bin/env bash
#
# Deploy this directory to the field unit and verify it took.
#
#   ./deploy.sh pi@<station>         # deploy to the named unit
#   ./deploy.sh pi@<station> --all   # restart the services even if nothing changed
#
# Runs local and on-Pi tests against a staging copy before promoting files,
# restarts only affected services, and verifies the running units afterward.

set -uo pipefail

FORCE_ALL=0
HOST=""
for arg in "$@"; do
    case "$arg" in
        --all)  FORCE_ALL=1 ;;
        -h|--help)
            sed -n '3,7p' "$0" | sed 's/^# \{0,1\}//'
            exit 0 ;;
        -*)     echo "unknown option: $arg" >&2; exit 2 ;;
        *)      HOST="$arg" ;;
    esac
done
[ -n "$HOST" ] || { echo "usage: $0 pi@<station> [--all]" >&2; exit 2; }

REMOTE_DIR="/home/pi/trisonica"
# Stage files first; promote to REMOTE_DIR only after tests pass on the Pi.
STAGE_DIR="/home/pi/trisonica.staging"
# Records the code hash last restarted and verified per unit.
STATE_FILE="/home/pi/trisonica/.deployed-state"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Multiplex SSH across steps to avoid repeated handshakes.
WORK="$(mktemp -d "${TMPDIR:-/tmp}/trisonica-deploy-XXXXXX")" || exit 1
CTL="$WORK/ssh"
SSH="ssh -o ConnectTimeout=15 -o BatchMode=yes -o ControlMaster=auto
     -o ControlPath=$CTL -o ControlPersist=120"
SCP="scp -o ControlPath=$CTL"

cleanup () {
    ssh -o ControlPath="$CTL" -O exit "$HOST" >/dev/null 2>&1
    rm -rf "$WORK"
}
trap cleanup EXIT

say  () { printf '\n\033[1m%s\033[0m\n' "$*"; }
ok   () { printf '  \033[32m+\033[0m %s\n' "$*"; }
bad  () { printf '  \033[31mx\033[0m %s\n' "$*"; }
info () { printf '    %s\n' "$*"; }

fail () { bad "$*"; exit 1; }

# Map each deployed file to its owning systemd unit (empty for docs/tests).
unit_for () {
    case "$1" in
        trisonica_field_logger.py|trisonica-logger.service)
            echo trisonica-logger ;;
        trisonica_usb_export.py|trisonica-usb-export.service)
            echo trisonica-usb-export ;;
        trisonica_status_server.py|trisonica-status.service)
            echo trisonica-status ;;
        trisonica_hdmi_status.py|trisonica-hdmi.service)
            echo trisonica-hdmi ;;
        trisonica_alert.py|trisonica-alert.service|trisonica-alert.timer)
            echo trisonica-alert ;;
        *)  echo "" ;;
    esac
}

# Combined SHA-256 of all files belonging to a unit.
unit_hash () {
    local u="$1" acc="" f
    for f in "${FILES[@]}"; do
        [ "$(unit_for "$f")" = "$u" ] || continue
        acc="$acc$(sha256sum "$f" | cut -d' ' -f1)"
    done
    printf '%s' "$acc" | sha256sum | cut -d' ' -f1
}

FILES=(
  trisonica_field_logger.py
  trisonica_usb_export.py
  trisonica_status_server.py
  trisonica_hdmi_status.py
  trisonica_alert.py
  test_field_logger.py
  test_status_server.py
  test_hdmi_status.py
  trisonica-logger.service
  trisonica-usb-export.service
  trisonica-status.service
  trisonica-hdmi.service
  trisonica-alert.service
  trisonica-alert.timer
  README.md
  GPS_SETUP.md
)

say "1. Local checks"

cd "$HERE" || fail "cannot enter $HERE"

for f in "${FILES[@]}"; do
    [ -f "$f" ] || fail "missing file: $f"
done

: >"$WORK/local_tests.log"
for suite in test_field_logger.py test_status_server.py test_hdmi_status.py; do
    python3 "$suite" >>"$WORK/local_tests.log" 2>&1 \
      || { tail -20 "$WORK/local_tests.log"
           fail "local tests failed ($suite) - not deploying"; }
done
ok "local tests pass ($(grep -c '^OK' "$WORK/local_tests.log") suites, \
$(grep -o 'Ran [0-9]* tests' "$WORK/local_tests.log" | awk '{n+=$2} END {print n" tests"}'))"

# AST gate: refuse deploy if any non-test module references poweroff or shutdown_marker.
MODULES=()
for f in "$HERE"/*.py; do
    case "$(basename "$f")" in test_*.py) continue ;; esac
    MODULES+=("$f")
done
[ ${#MODULES[@]} -gt 0 ] || fail "no python modules found in $HERE"

python3 - "${MODULES[@]}" <<'PY' || exit 1
import ast, sys

BANNED = ("poweroff", "shutdown_marker")
problems = []

# Resolve string node types dynamically so this runs on Python 3.7 (Str) and 3.12+ (Constant).
STR_NODES = tuple(t for t in (getattr(ast, "Constant", None),
                              getattr(ast, "Str", None)) if t is not None)


def string_literal(node):
    """Return string value for a string-literal AST node, or None."""
    if not isinstance(node, STR_NODES):
        return None
    value = getattr(node, "value", None)
    if value is None:
        value = getattr(node, "s", None)
    return value if isinstance(value, str) else None

for path in sys.argv[1:]:
    try:
        tree = ast.parse(open(path).read(), path)
    except SyntaxError as exc:
        problems.append("%s: does not parse (%s)" % (path, exc))
        continue

    docs = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef,
                             ast.FunctionDef, ast.AsyncFunctionDef)):
            if ast.get_docstring(node, clean=False) is not None:
                docs.add(id(node.body[0].value))

    for node in ast.walk(tree):
        text = string_literal(node)
        if text is not None:
            if id(node) in docs:
                continue
            hay = text
        elif isinstance(node, ast.Name):
            hay = node.id
        elif isinstance(node, ast.Attribute):
            hay = node.attr
        else:
            continue
        for word in BANNED:
            if word in str(hay).lower():
                problems.append("%s:%s: %r reachable from code"
                                % (path, getattr(node, "lineno", "?"), word))

if problems:
    sys.stderr.write("  x refusing to deploy - a module could power the unit off:\n")
    for p in problems:
        sys.stderr.write("      " + p + "\n")
    sys.exit(1)
PY
ok "no module can power the unit off"

say "2. Reaching the unit"

$SSH "$HOST" true 2>/dev/null \
  || fail "cannot reach $HOST - is the Pi powered on and connected to a network?"
ok "$HOST reachable"
info "$($SSH "$HOST" 'echo "$(hostname), up $(uptime -p)"')"

say "3. Staging files"

# Compare against current live checksums to know which units need a restart.
REMOTE_SUMS="$($SSH "$HOST" "cd $REMOTE_DIR 2>/dev/null && sha256sum ${FILES[*]} 2>/dev/null")"

CHANGED=()
for f in "${FILES[@]}"; do
    L=$(sha256sum "$f" | cut -d' ' -f1)
    R=$(printf '%s\n' "$REMOTE_SUMS" | awk -v f="$f" '$2 == f {print $1}')
    [ "$L" = "$R" ] || CHANGED+=("$f")
done

# Stage the full set so on-Pi tests import a consistent tree.
$SSH "$HOST" "mkdir -p $STAGE_DIR $REMOTE_DIR && rm -rf $STAGE_DIR/__pycache__" \
  || fail "cannot create $STAGE_DIR"
$SCP -q "${FILES[@]}" "$HOST:$STAGE_DIR/" || fail "scp to the staging area failed"

# Verify staged files by SHA-256.
VERIFY="$($SSH "$HOST" "cd $STAGE_DIR && sha256sum ${FILES[*]} 2>&1")" \
  || fail "cannot read back the staged files"
for f in "${FILES[@]}"; do
    L=$(sha256sum "$f" | cut -d' ' -f1)
    R=$(printf '%s\n' "$VERIFY" | awk -v f="$f" '$2 == f {print $1}')
    [ -n "$R" ]      || fail "missing on the Pi after copy: $f"
    [ "$L" = "$R" ]  || fail "checksum mismatch after copy: $f"
done
if [ ${#CHANGED[@]} -eq 0 ]; then
    ok "staged ${#FILES[@]} files, checksums match; none differ from live"
else
    ok "staged ${#FILES[@]} files, checksums match; ${#CHANGED[@]} differ: ${CHANGED[*]}"
fi

say "4. Tests on the Pi"

# Run tests against the staged tree under the Pi's Python 3.7 before promoting.
$SSH "$HOST" "cd $STAGE_DIR && python3 test_field_logger.py \
                            && python3 test_status_server.py \
                            && python3 test_hdmi_status.py" \
      >"$WORK/pi_tests.log" 2>&1 \
  || { tail -20 "$WORK/pi_tests.log"; fail "tests failed ON THE PI - nothing promoted, nothing restarted"; }
ok "tests pass on the Pi ($(grep -o 'Ran [0-9]* tests' "$WORK/pi_tests.log" \
      | awk '{n+=$2} END {print n" tests"}'))"

say "5. Promoting, installing units and restarting"

if [ ${#CHANGED[@]} -gt 0 ]; then
    $SSH "$HOST" "cd $STAGE_DIR && cp -p ${CHANGED[*]} $REMOTE_DIR/" \
      || fail "promoting the staged files failed"
    ok "promoted ${#CHANGED[@]} file(s) into $REMOTE_DIR"
else
    ok "live directory already matches the staged tree"
fi

# Restart units whose files changed or whose running state hash differs from disk.
DEPLOYED="$($SSH "$HOST" "cat $STATE_FILE 2>/dev/null")"

RESTART=""
add_restart () {
    case " $RESTART " in *" $1 "*) ;; *) RESTART="$RESTART $1" ;; esac
}
for f in "${CHANGED[@]:-}"; do
    u="$(unit_for "$f")"
    [ -n "$u" ] && add_restart "$u"
done
for u in trisonica-logger trisonica-usb-export trisonica-status trisonica-hdmi trisonica-alert; do
    have="$(printf '%s\n' "$DEPLOYED" | awk -v u="$u" '$1 == u {print $2}')"
    if [ "$(unit_hash "$u")" != "$have" ]; then
        add_restart "$u"
        if [ -n "$have" ]; then
            info "$u is not running the code on disk - restarting"
        else
            info "$u has no recorded deployment - restarting to establish one"
        fi
    fi
done
if [ "$FORCE_ALL" = "1" ]; then
    RESTART="trisonica-logger trisonica-usb-export trisonica-status trisonica-hdmi"
fi
RESTART="${RESTART# }"

# Restart trisonica-alert.timer (not the oneshot service) when alert files change.
ALERT_CHANGED=0
case " $RESTART " in *" trisonica-alert "*) ALERT_CHANGED=1 ;; esac
RESTART="$(printf '%s' "$RESTART" | sed 's/trisonica-alert//; s/  */ /g; s/^ //; s/ $//')"

$SSH "$HOST" "
  sudo cp $REMOTE_DIR/trisonica-logger.service $REMOTE_DIR/trisonica-usb-export.service $REMOTE_DIR/trisonica-status.service $REMOTE_DIR/trisonica-hdmi.service \
      $REMOTE_DIR/trisonica-alert.service $REMOTE_DIR/trisonica-alert.timer \
      /etc/systemd/system/ &&
  sudo systemctl daemon-reload &&
  sudo systemctl enable trisonica-logger trisonica-usb-export trisonica-status trisonica-hdmi &&
  sudo systemctl start trisonica-hdmi &&
  sudo systemctl enable --now trisonica-alert.timer
" >/dev/null 2>&1 || fail "installing the unit files failed"
ok "units installed and enabled (they come back after a power cut)"

if [ "$ALERT_CHANGED" = "1" ]; then
    $SSH "$HOST" "sudo systemctl restart trisonica-alert.timer" >/dev/null 2>&1 \
      || fail "could not restart the heartbeat timer"
    ok "heartbeat timer restarted"
fi

if [ -z "$RESTART" ]; then
    ok "no service code changed - nothing restarted, recording undisturbed"
else
    $SSH "$HOST" "sudo systemctl restart $RESTART" >/dev/null 2>&1 \
      || fail "restart failed: $RESTART"
    ok "restarted:$(printf ' %s' $RESTART)"
    sleep 12
fi

say "6. Verifying"

STATE="$($SSH "$HOST" '
  for s in trisonica-logger trisonica-usb-export trisonica-status trisonica-hdmi trisonica-alert.timer gpsd chrony tailscaled; do
    printf "%s=%s/%s " "$s" "$(systemctl is-active $s)" "$(systemctl show $s -p NRestarts --value)"
  done')" || fail "lost contact with $HOST while verifying - it may be fine; re-run"
[ -n "$STATE" ] || fail "no status returned from $HOST - cannot confirm anything"
info "$STATE"

# Verify active state and 0 restarts (catches Restart=always crash loops).
check_unit () {
    local unit="$1" field state restarts
    field=$(printf '%s\n' "$STATE" | tr ' ' '\n' | grep "^$unit=" | head -1)
    [ -n "$field" ] || fail "$unit did not report a status"
    state="${field#*=}"; restarts="${state#*/}"; state="${state%%/*}"
    [ "$state" = "active" ] || fail "$unit is $state after deploy"
    if [ -n "$restarts" ] && [ "$restarts" != "0" ]; then
        fail "$unit is active but has restarted $restarts times - it is crash-looping"
    fi
    ok "$unit running (0 restarts)"
}
check_unit trisonica-logger
check_unit trisonica-usb-export
check_unit trisonica-status
check_unit trisonica-hdmi
check_unit trisonica-alert.timer

# Measure CSV line growth over 30 s (long enough to absorb 8 kB buffer steps; uses awk since bc may be absent).
RATE="$($SSH "$HOST" '
  W=30
  F=$(ls -t /home/pi/trisonica-data/*.csv 2>/dev/null | head -1)
  if [ -z "$F" ]; then echo "nofile"; exit 0; fi
  A=$(wc -l < "$F"); sleep $W; B=$(wc -l < "$F")
  if [ "$F" != "$(ls -t /home/pi/trisonica-data/*.csv 2>/dev/null | head -1)" ]; then
      echo "rotated"; exit 0            # the logger opened a new file mid-sample
  fi
  awk -v a="$A" -v b="$B" -v w="$W" "BEGIN{printf \"%.2f\", (b-a)/w}"')"

case "$RATE" in
    nofile)  bad "no data file yet - the anemometer may be unplugged (the logger is still fine)" ;;
    rotated) ok  "data is flowing (the logger rotated its file during the check)" ;;
    "")      bad "could not measure the sample rate (the logger is still fine)" ;;
    *)
        info "sample rate: ${RATE} Hz (30 s window)"
        if awk -v r="$RATE" 'BEGIN{exit !(r > 5)}'; then
            ok "data is flowing"
        else
            bad "only ${RATE} Hz over 30 s - the anemometer may be unplugged (the logger is still fine)"
        fi ;;
esac

$SSH "$HOST" 'sudo journalctl -u trisonica-logger -n 6 --no-pager' 2>/dev/null \
  | grep -oE "(started|status:|schema:).*" | tail -3 | sed 's/^/    /'

# Record verified hashes only after all checks pass.
$SSH "$HOST" "printf '%s %s\n%s %s\n%s %s\n%s %s\n%s %s\n' \
    trisonica-logger '$(unit_hash trisonica-logger)' \
    trisonica-usb-export '$(unit_hash trisonica-usb-export)' \
    trisonica-status '$(unit_hash trisonica-status)' \
    trisonica-hdmi '$(unit_hash trisonica-hdmi)' \
    trisonica-alert '$(unit_hash trisonica-alert)' > $STATE_FILE" \
  || bad "could not record the deployed state (the next run will restart both units)"
ok "recorded the deployed state"

say "Done."
echo "  ssh $HOST"
echo "  ssh $HOST 'journalctl -u trisonica-logger -f'"
echo ""
