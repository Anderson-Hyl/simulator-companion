#!/bin/bash
# Send one command to the attached simulator driver, or inspect its liveness with --health.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
side="$1"
root="${DRIVER_ROOT:?Run it through the runner, or first eval "$(companion env <workspace>)"}"
directory="$root/$side"
if [ -s "$root/$side.current" ]; then directory="$(cat "$root/$side.current")"; fi
failure_file="${E2E_DRIVER_FAILURE_FILE:-}"
fail_driver() {
    echo "$1" >&2
    if [ -n "$failure_file" ]; then
        (set -C; printf '%s\n' "$1" > "$failure_file") 2>/dev/null || true
    fi
    exit 2
}
check_driver() {
    if [ -n "$failure_file" ] && [ -s "$failure_file" ]; then exit 2; fi
    if [ -s "$directory/connection-error.txt" ]; then fail_driver "$(cat "$directory/connection-error.txt")"; fi
    [ -s "$directory/status.txt" ] || fail_driver "The $side test runner is offline."
    local state runner_pid extra
    read -r state runner_pid extra < "$directory/status.txt" || true
    if [[ "$runner_pid" =~ ^[0-9]+$ ]] && ! kill -0 "$runner_pid" 2>/dev/null; then
        fail_driver "The $side UI test runner exited."
    fi
    if [ -s "$root/$side.pid" ] && ! kill -0 "$(cat "$root/$side.pid")" 2>/dev/null; then
        fail_driver "The $side XCTest session ended."
    fi
    # Older binaries wrote a date after 'ready'. Their session log reveals a runner restart.
    if ! [[ "$runner_pid" =~ ^[0-9]+$ ]] && [ -f "$root/$side-run.log" ] &&
        tail -40 "$root/$side-run.log" | grep -E "Restarting after unexpected exit|Test Case .* testDrive.* (failed|passed) \\(|\\*\\* TEST EXECUTE (FAILED|SUCCEEDED)" >/dev/null; then
        fail_driver "The $side UI test runner is no longer attached."
    fi
}
check_driver
if [ "$2" = --health ]; then exit 0; fi
command="$2"
if [ "$command" = - ]; then IFS= read -rd '' command || [ -n "$command" ]; fi
if [ "${COMPANION_TRACE_DRIVE:-}" = "1" ] && [ -n "${RUN_DIR:-}" ]; then
    printf '%s' "$command" | python3 "$here/timeline.py" --drive "$RUN_DIR" "${COMPANION_TRACE_CASE:-}" "${COMPANION_TRACE_STEP:-}" "$side" 2>/dev/null || true
fi
timeout_seconds="${3:-}"
if [ -z "$timeout_seconds" ]; then
    timeout_seconds="$(printf '%s' "$command" | PYTHONPATH="$here" python3 -c 'import json, sys; from packkit import driver_wait_seconds; print(driver_wait_seconds(json.load(sys.stdin)["action"]))')"
fi
identifier="$(date +%s)-$$-$RANDOM"
command_path="$directory/cmd-$identifier.json"
# The transient request may hold credential input.
umask 077
trap 'rm -f "$command_path" "$directory/.cmd-$identifier.tmp"' EXIT
printf '%s' "$command" > "$directory/.cmd-$identifier.tmp"
mv "$directory/.cmd-$identifier.tmp" "$command_path"
deadline=$(( SECONDS + timeout_seconds ))
last_check=$SECONDS
while [ ! -f "$directory/res-$identifier.json" ]; do
    if [ "$SECONDS" -ne "$last_check" ]; then
        check_driver
        last_check=$SECONDS
    fi
    if [ "$SECONDS" -ge "$deadline" ]; then
        reason="The $side test runner did not answer within ${timeout_seconds}s. Command completion is unknown; inspect the screen before repeating input."
        if [ -s "$root/$side.current" ]; then printf '%s\n' "$reason" > "$directory/connection-error.txt"; fi
        fail_driver "$reason"
    fi
    sleep 0.1
done
cat "$directory/res-$identifier.json"
echo
