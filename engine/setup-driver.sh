#!/bin/bash
# Build the XCUITest drivers for the selected targets into $E2E_WORK; nothing is written into a project.
# The engine ships the generated E2EDriver.xcodeproj, so XcodeGen is needed only after editing project.yml
# (regenerate with `xcodegen generate` in engine/driver and keep the result).
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
work="${E2E_WORK:?Run it through the runner, or first eval "$(companion env <workspace>)"}"
read -ra sides <<< "${E2E_SIDES:-phone watch}"
rm -rf "$work/driver"; mkdir -p "$work"
cp -R "$here/driver" "$work/driver"
cd "$work/driver"
if [ ! -d E2EDriver.xcodeproj ]; then
    command -v xcodegen >/dev/null || { echo "The driver project is missing and XcodeGen is not installed." >&2; exit 2; }
    xcodegen generate --quiet
fi
seen_builds=""
for side in "${sides[@]}"; do
    eval "$(python3 "$here/target-info.py" "$side")"
    build_key="${target_scheme}|${target_destination}"
    case "$seen_builds" in *"|$build_key|"*) continue ;; esac
    seen_builds="${seen_builds}|${build_key}|"
    build_log="$work/build-$side.log"
    if ! xcodebuild -project E2EDriver.xcodeproj -scheme "$target_scheme" -destination "$target_destination" \
        -derivedDataPath "$work/dd" build-for-testing > "$build_log" 2>&1; then
        tail -40 "$build_log" >&2
        exit 1
    fi
    grep -E "TEST BUILD (SUCCEEDED|FAILED)" "$build_log" || true
done
