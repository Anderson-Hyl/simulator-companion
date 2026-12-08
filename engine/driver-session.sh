#!/bin/bash
# Run one driver's xcodebuild session without letting it boot a simulator.
# Usage: driver-session.sh <udid-or-host> <pid file> <error file> <command...>
#
# When <udid-or-host> is empty or "host" (macOS targets), runs the command directly without simctl.
# For simulator targets, xcodebuild boots a shut-down simulator when it starts or relaunches a dead
# runner, so this wrapper ends the session as soon as its simulator leaves the booted state.
set -uo pipefail
udid="$1"; pid_file="$2"; error_file="$3"; shift 3
"$@" &
child=$!
printf '%s\n' "$child" > "$pid_file"
stop_session() {
    trap '' TERM INT HUP
    kill %1 2>/dev/null
    wait "$child"
    exit 143
}
trap stop_session TERM INT HUP
if [ -z "$udid" ] || [ "$udid" = host ]; then
    wait "$child"
    exit $?
fi
while kill -0 "$child" 2>/dev/null; do
    # A failed listing says nothing about the device, so only a listed, non-booted device counts.
    line="$(xcrun simctl list devices 2>/dev/null | grep -F "($udid)" || true)"
    if [ -n "$line" ] && ! printf '%s' "$line" | grep -qF "(Booted)"; then
        state="$(printf '%s' "$line" | sed -E 's/.*\(([A-Za-z ]+)\)[[:space:]]*$/\1/')"
        printf 'The simulator %s is %s, so its driver stopped instead of booting it again. Boot it only if the person asks: booting starts its apps fresh.\n' \
            "$udid" "$state" > "$error_file"
        kill %1 2>/dev/null
        break
    fi
    sleep 1
done
wait "$child"
