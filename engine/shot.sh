#!/bin/bash
# Usage: shot.sh <phone|watch> <output.png> [max size]
# Capture the selected simulator display independently of the app's XCTest connection.
set -euo pipefail
case "$1" in
    phone) device="${PHONE_UDID:-}" ;;
    watch) device="${WATCH_UDID:-}" ;;
    *) exit 2 ;;
esac
if [ -n "$device" ]; then
    xcrun simctl io "$device" screenshot "$2"
    sips -Z "${3:-600}" "$2" >/dev/null
else
    here="$(cd "$(dirname "$0")" && pwd)"
    result="$("$here/drive.sh" "$1" '{"action":"screenshot"}' 180)"
    file="$(printf '%s' "$result" | python3 -c 'import json,sys; print(json.load(sys.stdin)["file"])')"
    sips -Z "${3:-600}" "$file" --out "$2" >/dev/null
fi
echo "$2"
