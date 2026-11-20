#!/bin/bash
# Run one driver's xcodebuild session without letting it boot its simulator.
# Usage: driver-session.sh <udid> <pid file> <error file> <command...>
#
# xcodebuild boots a shut-down simulator when it starts, and relaunches a test runner that died,
# booting the simulator again. When Xcode's DeviceHub quit on 2026-11-20 it shut both simulators
# down, and the driver sessions booted them again 20 s later with fresh apps. Killing such a session
# afterwards shut them down once more. So restart-drivers.sh starts a session only on a booted
# simulator, and this wrapper ends the session as soon as the simulator leaves the booted state,
# before xcodebuild can boot it. The reason goes to the error file, which drive.sh reports.
set -uo pipefail
udid="$1"; pid_file="$2"; error_file="$3"; shift 3
"$@" &
child=$!
printf '%s\n' "$child" > "$pid_file"
trap 'kill "$child" 2>/dev/null' TERM INT HUP
while kill -0 "$child" 2>/dev/null; do
    # A failed listing says nothing about the device, so only a listed, non-booted device counts.
    line="$(xcrun simctl list devices 2>/dev/null | grep -F "($udid)" || true)"
    if [ -n "$line" ] && ! printf '%s' "$line" | grep -qF "(Booted)"; then
        state="$(printf '%s' "$line" | sed -E 's/.*\(([A-Za-z ]+)\)[[:space:]]*$/\1/')"
        printf 'The simulator %s is %s, so its driver stopped instead of booting it again. Boot it only if the person asks: booting starts its apps fresh.\n' \
            "$udid" "$state" > "$error_file"
        kill "$child" 2>/dev/null
        break
    fi
    sleep 1
done
wait "$child"
