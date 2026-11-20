#!/bin/bash
# Attach the UI drivers to the installed apps on the selected simulators.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
work="${E2E_WORK:?Run it through the runner, or first eval "$(companion env <workspace>)"}"
root="${DRIVER_ROOT:?Run it through the runner, or first eval "$(companion env <workspace>)"}"
read -ra sides <<< "${E2E_SIDES:-phone watch}"
# Detect another checkout driving this simulator before either test bundle is launched.
for side in "${sides[@]}"; do
    if [ "$side" = phone ]; then scheme=PhoneDriver; udid=$PHONE_UDID
    else scheme=WatchDriver; udid=$WATCH_UDID; fi
    own="$(cat "$root/$side.pid" 2>/dev/null || true)"
    conflict="$(ps -axo pid=,command= | awk -v own="$own" -v udid="$udid" -v scheme="$scheme" -v project="$work/driver/E2EDriver.xcodeproj" '
        $2 ~ /(^|\/)xcodebuild$/ && index($0, "E2EDriver.xcodeproj ") &&
        index($0, "-scheme " scheme " ") && index($0, "id=" udid) && /test-without-building/ &&
        !($1 == own && index($0, project " ")) {print $1}')"
    if [ -n "$conflict" ]; then
        echo "The $side simulator is in use by another $scheme session (PID $conflict). End that session before retrying." >&2
        exit 2
    fi
done
# xcodebuild boots a shut-down simulator, which starts its apps fresh; that is the person's decision.
for side in "${sides[@]}"; do
    if [ "$side" = phone ]; then udid=$PHONE_UDID; else udid=$WATCH_UDID; fi
    line="$(xcrun simctl list devices | grep -F "($udid)" || true)"
    if [ -z "$line" ]; then echo "No $side simulator $udid exists." >&2; exit 4; fi
    if ! printf '%s' "$line" | grep -qF "(Booted)"; then
        echo "The $side simulator $udid is not booted. Boot it only if the person asks: booting starts its apps fresh." >&2
        exit 4
    fi
done
if [ "${1:-}" = --check ]; then exit 0; fi
cd "$work/driver"
mkdir -p "$root"
for side in "${sides[@]}"; do
    file="$root/$side.pid"
    if [ -f "$file" ]; then
        pid="$(cat "$file")"
        if [[ "$pid" =~ ^[0-9]+$ ]] && ps -p "$pid" -o args= | grep -F -- "$work/driver/E2EDriver.xcodeproj" >/dev/null; then
            # Let testDrive return cleanly before installing another runner on the same device.
            if ! "$here/drive.sh" "$side" '{"action":"stop"}' 4 >/dev/null 2>&1; then
                kill "$pid" 2>/dev/null || true
            fi
            for _ in $(seq 1 30); do
                kill -0 "$pid" 2>/dev/null || break
                sleep 1
            done
            if kill -0 "$pid" 2>/dev/null; then
                echo "The previous $side XCTest session is still closing (PID $pid)." >&2; exit 2
            fi
        fi
    fi
done
# A unique directory per attachment prevents stale ready files and old responses.
for side in "${sides[@]}"; do
    if [ "$side" = phone ]; then scheme=PhoneDriver; platform="iOS Simulator"; udid=$PHONE_UDID
    else scheme=WatchDriver; platform="watchOS Simulator"; udid=$WATCH_UDID; fi
    dir="$(mktemp -d "$root/$side-XXXXXX")"
    printf '%s\n' "$dir" > "$root/$side.current"
    # driver-session.sh writes the xcodebuild PID, which the conflict check above and drive.sh look for.
    rm -f "$root/$side.pid"
    nohup "$here/driver-session.sh" "$udid" "$root/$side.pid" "$dir/connection-error.txt" \
        env TEST_RUNNER_DRIVER_DIR="$dir" xcodebuild -project "$work/driver/E2EDriver.xcodeproj" -scheme "$scheme" \
        -destination "platform=$platform,id=$udid" -derivedDataPath "$work/dd" test-without-building \
        > "$root/$side-run.log" 2>&1 </dev/null &
    for _ in $(seq 1 50); do [ -s "$root/$side.pid" ] && break; sleep 0.1; done
done
for side in "${sides[@]}"; do
    dir="$(cat "$root/$side.current")"
    for _ in $(seq 1 120); do
        [ ! -s "$dir/status.txt" ] || break
        if ! kill -0 "$(cat "$root/$side.pid")" 2>/dev/null; then tail -12 "$root/$side-run.log" >&2; exit 1; fi
        sleep 1
    done
    [ -s "$dir/status.txt" ] || { echo "The $side runner did not become ready. See $root/$side-run.log." >&2; exit 1; }
done
for side in "${sides[@]}"; do
    if [ "$side" = phone ]; then bundle="${PHONE_BUNDLE:?Set the phone app bundle ID}"
    else bundle="${WATCH_BUNDLE:?Set the watch app bundle ID}"; fi
    "$here/drive.sh" "$side" "{\"action\":\"activate\",\"bundleId\":\"$bundle\"}" 60 | grep -q '"ok":true'
done
