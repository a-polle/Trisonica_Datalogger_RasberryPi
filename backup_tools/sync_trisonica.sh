#!/bin/sh
# Wrapper invoking trisonica_backup.py (located alongside this script or one
# directory up) and forwarding all arguments.
here=$(dirname "$0")
for candidate in "$here/trisonica_backup.py" "$here/../trisonica_backup.py"; do
    if [ -f "$candidate" ]; then
        exec /usr/bin/python3 "$candidate" "$@"
    fi
done
echo "sync_trisonica.sh: cannot find trisonica_backup.py near $here" >&2
exit 1
