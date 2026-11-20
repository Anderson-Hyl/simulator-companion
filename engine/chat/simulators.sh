#!/bin/bash
# Run one command against the workspace's simulators from the side chat.
# Usage: simulators.sh <command> [args...]
#   e.g. simulators.sh "$COMPANION_ENGINE/drive.sh" watch '{"action":"tree"}'
#
# Takes the same lock as runs and keeps it until the chat turn ends, so Run waits while the chat
# drives the simulators. Attaches the UI drivers once per turn; the drivers exit after 30 idle minutes.
#
#        simulators.sh --boot   boots shut-down simulators; only when the user asked for it
#
# Exit status: 3 a run holds the simulators; 4 a simulator is shut down; 5 the drivers are still
# attaching, so run the same command again shortly; otherwise the command's own status.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
engine="$(dirname "$here")"
workspace="${COMPANION_WORKSPACE:?Run this from a side chat turn.}"
turn_pid="${CHAT_TURN_PID:?Run this from a side chat turn.}"
turn_dir="${CHAT_TURN_DIR:?Run this from a side chat turn.}"
mkdir -p "$turn_dir/evidence"
eval "$(python3 "$engine/flow_runner.py" env "$turn_dir/evidence")"

state() {
    xcrun simctl list devices --json | python3 -c 'import json,sys; u=sys.argv[1]; print(next((d["state"] for ds in json.load(sys.stdin)["devices"].values() for d in ds if d["udid"]==u), "missing"))' "$1"
}
if [ "${1:-}" = --boot ]; then
    # `simctl boot` returns once booting has started, so an interrupted tool call cannot leave a
    # device half-booted. The apps start fresh; nothing that was in progress comes back.
    for udid in ${PHONE_UDID:-} ${WATCH_UDID:-}; do
        if [ "$(state "$udid")" = Shutdown ]; then xcrun simctl boot "$udid"; fi
    done
    for udid in ${PHONE_UDID:-} ${WATCH_UDID:-}; do xcrun simctl bootstatus "$udid" >/dev/null; done
    echo "Booted ${PHONE_UDID:-} ${WATCH_UDID:-}. Their apps start fresh."
    exit 0
fi
# Attaching a driver boots a shut-down simulator, which starts its apps fresh and loses any
# session in progress. That is the user's decision, so refuse instead.
for udid in ${PHONE_UDID:-} ${WATCH_UDID:-}; do
    current="$(state "$udid")"
    if [ "$current" != Booted ]; then
        echo "Simulator $udid is $current. Boot it with --boot only if the user asked for it: booting starts its apps fresh." >&2
        exit 4
    fi
done

owner="$(cat "$E2E_LOCK" 2>/dev/null || true)"
if [ "$owner" != "$turn_pid" ] && ! shlock -p "$turn_pid" -f "$E2E_LOCK"; then
    echo "A run is using the simulators (PID $(cat "$E2E_LOCK" 2>/dev/null)). Ask again after it finishes." >&2
    exit 3
fi

# The agent CLI kills a tool call that runs too long. Killing xcodebuild while it launches a driver
# shuts the simulators down, so the attachment runs in its own session and outlives the tool call.
if [ ! -e "$turn_dir/drivers-ready" ]; then
    if ! { [ -s "$turn_dir/connect.pid" ] && kill -0 "$(cat "$turn_dir/connect.pid")" 2>/dev/null; }; then
        rm -f "$turn_dir/connect.status"
        python3 - "$E2E_CONNECT" "$turn_dir" <<'PY'
import os, subprocess, sys
connect, turn = sys.argv[1], sys.argv[2]
with open(os.path.join(turn, "connect.log"), "ab") as log:
    process = subprocess.Popen(["/bin/bash", "-c", '"$0"; echo $? > "$1/connect.status"', connect, turn],
                               stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
with open(os.path.join(turn, "connect.pid"), "w") as stream:
    stream.write(str(process.pid))
PY
    fi
    for _ in $(seq 1 "${CHAT_CONNECT_WAIT:-90}"); do
        [ -s "$turn_dir/connect.status" ] && break
        sleep 1
    done
    if [ ! -s "$turn_dir/connect.status" ]; then
        echo "The UI drivers are still attaching. Run the same command again in a minute. Log: $turn_dir/connect.log" >&2
        exit 5
    fi
    if [ "$(cat "$turn_dir/connect.status")" != 0 ]; then
        tail -12 "$turn_dir/connect.log" >&2
        rm -f "$turn_dir/connect.status" "$turn_dir/connect.pid"
        exit 1
    fi
    touch "$turn_dir/drivers-ready"
fi
cd "$workspace"
exec "$@"
