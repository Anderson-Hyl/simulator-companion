#!/bin/bash
# Make the selected simulators' UI drivers ready: reuse responsive ones, rebuild the driver when its
# source changed, attach again otherwise. Then run the pack's prepare.sh, if it has one.
# Called before every run and by the side chat's simulators.sh.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
work="${E2E_WORK:?}"
root="${DRIVER_ROOT:?}"
read -ra sides <<< "${E2E_SIDES:-phone watch}"
pair="${PHONE_UDID:-}/${WATCH_UDID:-}/${PHONE_BUNDLE:-}/${WATCH_BUNDLE:-}"
"$here/restart-drivers.sh" --check
# A content hash, not a modification time: copying or updating the engine must not hide a change.
source_hash="$(cd "$here/driver" && find . -type f ! -name .DS_Store ! -path '*/xcuserdata/*' -print0 | sort -z |
    xargs -0 shasum | shasum | cut -c1-16)"
stamp="$work/dd/.driver-source"
built() { [ -s "$stamp" ] && [ "$(cat "$stamp")" = "$source_hash" ]; }
responsive() {
    [ -e "$root/pair" ] && [ "$(cat "$root/pair")" = "$pair" ] || return 1
    for side in "${sides[@]}"; do
        "$here/drive.sh" "$side" '{"action":"exists","identifier":"workbench-health-check","timeout":0}' 8 | grep -q '"ok":true' || return 1
    done
}
if ! built || ! responsive; then
    if ! built; then
        "$here/setup-driver.sh"
        printf '%s\n' "$source_hash" > "$stamp"
    fi
    "$here/restart-drivers.sh"
    printf '%s\n' "$pair" > "$root/pair"
fi
if [ -n "${COMPANION_PACK:-}" ] && [ -x "$COMPANION_PACK/prepare.sh" ]; then
    "$COMPANION_PACK/prepare.sh"
fi
