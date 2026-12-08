#!/bin/bash
# Make the selected targets' UI drivers ready: reuse responsive ones, rebuild the driver when its
# source changed, attach again otherwise. Then run the pack's prepare.sh, if it has one.
set -euo pipefail
if [[ "${COMPANION_HEADLESS_DEFAULT:-}" = 1 && "${COMPANION_NATIVE_SMOKE:-}" != 1 ]]; then
    echo 'This workspace defaults to headless testing. Native attachment requires explicit consent and COMPANION_NATIVE_SMOKE=1.' >&2
    exit 2
fi
here="$(cd "$(dirname "$0")" && pwd)"
work="${E2E_WORK:?}"
root="${DRIVER_ROOT:?}"
read -ra sides <<< "${E2E_SIDES:-phone watch}"
pair="$(python3 "$here/target-info.py" --pair-key)"
"$here/restart-drivers.sh" --check
# Fixtures and a target app may be needed before XCTest can even activate that app.
# Packs run in order: the shared app pack, then the workspace's feature pack.
for pack_dir in "${COMPANION_PACK:-}" "${COMPANION_FEATURE_PACK:-}"; do
    if [ -n "$pack_dir" ] && [ -x "$pack_dir/prepare-environment.sh" ]; then
        echo "Running pack prepare-environment.sh ($pack_dir)…"
        "$pack_dir/prepare-environment.sh"
    fi
done
# A content hash, not a modification time: copying or updating the engine must not hide a change.
source_hash="$(cd "$here/driver" && find . -type f ! -name .DS_Store ! -path '*/xcuserdata/*' -print0 | sort -z |
    xargs -0 shasum | shasum | cut -c1-16)"
stamp="$work/dd/.driver-source"
built() { [ -s "$stamp" ] && [ "$(cat "$stamp")" = "$source_hash" ]; }
responsive() {
    [ -e "$root/pair" ] && [ "$(cat "$root/pair")" = "$pair" ] || return 1
    for side in "${sides[@]}"; do
        "$here/drive.sh" "$side" '{"action":"exists","identifier":"companion-health-check","timeout":0}' 8 | grep -q '"ok":true' || return 1
    done
}
if ! built || ! responsive; then
    if ! built; then
        echo "Building UI driver…"
        "$here/setup-driver.sh"
        mkdir -p "$(dirname "$stamp")"
        printf '%s\n' "$source_hash" > "$stamp"
    fi
    "$here/restart-drivers.sh"
    printf '%s\n' "$pair" > "$root/pair"
fi
for pack_dir in "${COMPANION_PACK:-}" "${COMPANION_FEATURE_PACK:-}"; do
    if [ -n "$pack_dir" ] && [ -x "$pack_dir/prepare.sh" ]; then
        echo "Running pack prepare.sh ($pack_dir)…"
        "$pack_dir/prepare.sh"
    fi
done
