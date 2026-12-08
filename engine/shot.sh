#!/bin/bash
# Usage: shot.sh <side> <output.png> [max size]
# Capture the selected simulator display via simctl, or the macOS target window via its UI driver.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
side="$1"
out="$2"
if [ "${COMPANION_TRACE_DRIVE:-}" = "1" ] && [ -n "${RUN_DIR:-}" ]; then
    python3 "$here/timeline.py" --shot "$RUN_DIR" "${COMPANION_TRACE_CASE:-}" "${COMPANION_TRACE_STEP:-}" "$side" "$out" 2>/dev/null || true
fi
eval "$(python3 "$here/target-info.py" "$side")"
default_size=600
if [ "$target_platform" = macos ] || [ "$target_platform" = ipados ]; then
    default_size=1200
fi
size="${3:-$default_size}"

if [ "$target_uses_simulator" = 1 ] && [ -n "$target_udid" ]; then
    if ! message=$(xcrun simctl io "$target_udid" screenshot "$out" 2>&1); then
        if [[ "$message" != *"Cannot choose between"* ]]; then
            printf '%s\n' "$message" >&2
            exit 1
        fi
        result="$(COMPANION_TRACE_DRIVE=0 "$here/drive.sh" "$side" '{"action":"screenshot"}' 180)"
        file="$(printf '%s' "$result" | python3 -c 'import json,sys; print(json.load(sys.stdin)["file"])')"
        cp "$file" "$out"
    fi
    sips -Z "$size" "$out" >/dev/null
else
    result="$(COMPANION_TRACE_DRIVE=0 "$here/drive.sh" "$side" '{"action":"screenshot"}' 180)"
    file="$(printf '%s' "$result" | python3 -c 'import json,sys; print(json.load(sys.stdin)["file"])')"
    sips -Z "$size" "$file" --out "$out" >/dev/null
fi
echo "$out"
