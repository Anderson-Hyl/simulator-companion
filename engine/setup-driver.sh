#!/bin/bash
# Build the XCUITest driver for the selected simulators into $E2E_WORK; nothing is written into a project.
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
for side in "${sides[@]}"; do
    if [ "$side" = phone ]; then scheme=PhoneDriver; destination="platform=iOS Simulator,id=$PHONE_UDID"
    else scheme=WatchDriver; destination="platform=watchOS Simulator,id=$WATCH_UDID"; fi
    xcodebuild -project E2EDriver.xcodeproj -scheme "$scheme" -destination "$destination" \
        -derivedDataPath "$work/dd" build-for-testing 2>&1 | grep -E "error:|TEST BUILD"
done
