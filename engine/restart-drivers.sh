#!/bin/bash
# Attach the UI drivers to the target apps on the selected simulators or macOS host.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
work="${E2E_WORK:?Run it through the runner, or first eval "$(companion env <workspace>)"}"
root="${DRIVER_ROOT:?Run it through the runner, or first eval "$(companion env <workspace>)"}"
read -ra sides <<< "${E2E_SIDES:-phone watch}"

# Recognize sessions only in this cache or an older cache for the exact same destinations.
works=("$work")
while IFS= read -r legacy; do
    if [ -n "$legacy" ]; then works+=("$legacy"); fi
done <<< "${E2E_LEGACY_WORKS:-}"
previous_files=()
previous_pids=()
previous_commands=()
for side in "${sides[@]}"; do
    eval "$(python3 "$here/target-info.py" "$side")"
    if [ "$target_uses_simulator" = 1 ] && [ -z "$target_udid" ]; then
        echo "Missing simulator UDID for $side." >&2; exit 4
    fi
    sessions="$(ps -ww -axo pid=,command= | awk -v udid="$target_udid" '
        $2 ~ /(^|\/)xcodebuild$/ && index($0, "E2EDriver.xcodeproj ") && / test(-without-building)?( |$)/ {
            count = split($0, destinations, /[[:space:]]-destination[[:space:]]+/)
            for (i = 2; i <= count; i++) {
                value = destinations[i]
                sub(/[[:space:]]+(-[^[:space:]]+|test(-without-building)?)([[:space:]]|$).*/, "", value)
                gsub(/"/, "", value)
                fields = split(value, parts, ",")
                for (j = 1; j <= fields; j++) {
                    sub(/^[[:space:]]+/, "", parts[j]); sub(/[[:space:]]+$/, "", parts[j])
                    if ((udid != "" && toupper(parts[j]) == "ID=" toupper(udid)) ||
                        (udid == "" && parts[j] == "platform=macOS")) {
                        print $0
                        next
                    }
                }
            }
        }')"
    slot_file=""; slot_pid=""; slot_command=""
    while read -r pid command; do
        [ -n "$pid" ] || continue
        matched=""
        for candidate in "${works[@]}"; do
            [[ "$command" == *" -project $candidate/driver/E2EDriver.xcodeproj "* &&
               "$command" == *" -scheme $target_scheme "* &&
               "$command" == *" -destination $target_destination "* ]] || continue
            control="$candidate/control"
            if [ "$candidate" = "$work" ]; then control="$root"; fi
            for file in "$control"/*.pid; do
                if [ -f "$file" ] && [ "$(<"$file")" = "$pid" ]; then
                    matched="$file"
                    break
                fi
            done
        done
        if [ -z "$matched" ] || [ -n "$slot_file" ]; then
            echo "The $side target is in use by another $target_scheme session (PID $pid). End that session before retrying." >&2
            exit 2
        fi
        slot_file="$matched"; slot_pid="$pid"; slot_command="$command"
    done <<< "$sessions"
    previous_files+=("$slot_file"); previous_pids+=("$slot_pid"); previous_commands+=("$slot_command")
done

# xcodebuild boots a shut-down simulator, which starts its apps fresh; that is the person's decision.
for side in "${sides[@]}"; do
    eval "$(python3 "$here/target-info.py" "$side")"
    if [ "$target_uses_simulator" != 1 ]; then continue; fi
    line="$(xcrun simctl list devices | grep -F "($target_udid)" || true)"
    if [ -z "$line" ]; then echo "No $side simulator $target_udid exists." >&2; exit 4; fi
    if ! printf '%s' "$line" | grep -qF "(Booted)"; then
        echo "The $side simulator $target_udid is not booted. Boot it only if the person asks: booting starts its apps fresh." >&2
        exit 4
    fi
done
if [ "${1:-}" = --check ]; then exit 0; fi

cd "$work/driver"
mkdir -p "$root"
for index in "${!sides[@]}"; do
    file="${previous_files[$index]}"
    [ -n "$file" ] || continue
    pid="${previous_pids[$index]}"
    slot="$(basename "$file" .pid)"
    same_session() {
        [ -f "$file" ] && [ "$(<"$file")" = "$pid" ] &&
            [ "$(ps -ww -p "$pid" -o command=)" = "${previous_commands[$index]}" ]
    }
    if same_session; then
        if ! DRIVER_ROOT="$(dirname "$file")" "$here/drive.sh" "$slot" '{"action":"stop"}' 4 >/dev/null 2>&1; then
            if same_session; then kill "$pid" 2>/dev/null || true; fi
        fi
        for _ in $(seq 1 30); do
            same_session || break
            sleep 1
        done
        if same_session; then
            echo "The previous $slot XCTest session is still closing (PID $pid)." >&2; exit 2
        fi
    fi
done

# New sessions stay in the attachment command's process group until it returns. Stop can
# cancel them before releasing target locks; later runner steps use different process groups.
started_sessions=()
retire_incomplete_attachment() {
    local status=$? job session
    if [ "$status" -eq 0 ]; then return; fi
    # Address shell jobs rather than PID files: a wrapper that has exited no longer owns its PID.
    for job in $(jobs -r | awk '/^\[[0-9]+\]/ {sub(/^\[/, "", $1); sub(/\].*$/, "", $1); print $1}'); do
        kill "%$job" 2>/dev/null || true
    done
    for session in ${started_sessions[@]+"${started_sessions[@]}"}; do wait "$session" 2>/dev/null || true; done
}
trap retire_incomplete_attachment EXIT
trap 'exit 143' TERM

# A unique directory per attachment prevents stale ready files and old responses.
for side in "${sides[@]}"; do
    eval "$(python3 "$here/target-info.py" "$side")"
    echo "Starting $side driver ($target_scheme)…"
    session_target="${target_udid:-host}"
    if [ "$target_platform" = macos ]; then
        # The generated MacDriver XCTest runner is sandboxed even when the app under test is not.
        # Let XCTest create its own session directory on first launch, inside its container.
        dir="$HOME/Library/Containers/dev.simulator-companion.macdriver.xctrunner/Data/Library/Caches/simulator-companion/$(uuidgen)"
    else
        dir="$(mktemp -d "$root/$side-XXXXXX")"
    fi
    printf '%s\n' "$dir" > "$root/$side.current"
    rm -f "$root/$side.pid"
    "$here/driver-session.sh" "$session_target" "$root/$side.pid" "$dir/connection-error.txt" \
        env TEST_RUNNER_DRIVER_DIR="$dir" xcodebuild -project "$work/driver/E2EDriver.xcodeproj" -scheme "$target_scheme" \
        -destination "$target_destination" -derivedDataPath "$work/dd" test-without-building \
        </dev/null >"$root/$side-run.log" 2>&1 &
    started_sessions+=("$!")
    for _ in $(seq 1 50); do [ -s "$root/$side.pid" ] && break; sleep 0.1; done
done

for side in "${sides[@]}"; do
    echo "Waiting for $side driver to become ready…"
    dir="$(cat "$root/$side.current")"
    for _ in $(seq 1 120); do
        [ ! -s "$dir/status.txt" ] || break
        if ! kill -0 "$(cat "$root/$side.pid")" 2>/dev/null; then
            log="$root/$side-run.log"
            tail -12 "$log" >&2
            result="$(awk '/^[[:space:]]*\/.*\.xcresult$/ {sub(/^[[:space:]]+/, ""); path=$0} END {print path}' "$log")"
            detail=""
            if [ -d "$result" ]; then
                detail="$(xcrun xcresulttool get test-results summary --path "$result" 2>/dev/null | python3 -c 'import json,sys; print("; ".join(f["failureText"] for f in json.load(sys.stdin).get("testFailures", [])))' 2>/dev/null || true)"
            fi
            echo "The $side driver exited before attachment: ${detail:-see $log}" >&2
            exit 1
        fi
        sleep 1
    done
    [ -s "$dir/status.txt" ] || { echo "The $side runner did not become ready. See $root/$side-run.log." >&2; exit 1; }
done

for side in "${sides[@]}"; do
    eval "$(python3 "$here/target-info.py" "$side")"
    [ -n "$target_bundle" ] || { echo "Set the $side app bundle ID." >&2; exit 1; }
    echo "Activating $target_bundle on ${side}…"
    "$here/drive.sh" "$side" "{\"action\":\"activate\",\"bundleId\":\"$target_bundle\"}" 60 | grep -q '"ok":true'
done
