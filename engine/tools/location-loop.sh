#!/bin/bash
# Feed a simulator a slow walking loop (about 20 m square) so location updates keep arriving.
# A fixed `simctl location set` sends one update; apps that need a fresh fix (for example one under
# 5 s old) then stall. Default centre: Xcode's "Apple" simulated location (Cupertino).
# Usage: location-loop.sh <udid> [lat] [lon] [loops]
set -euo pipefail
udid="$1"
lat="${2:-37.33460}"; lon="${3:--122.00900}"; loops="${4:-150}"
pid_dir="${DRIVER_ROOT:-/tmp}"
mkdir -p "$pid_dir"
pid_file="$pid_dir/location-$udid.pid"
if [ -s "$pid_file" ]; then
    old_pid="$(cat "$pid_file" 2>/dev/null || true)"
    if [[ "$old_pid" =~ ^[0-9]+$ ]] && kill -0 "$old_pid" 2>/dev/null; then
        kill "$old_pid" 2>/dev/null || true
    fi
fi
python3 - "$lat" "$lon" "$loops" <<'PY' | xcrun simctl location "$udid" start --speed=1.2 --interval=1 - &
import sys
lat, lon, loops = float(sys.argv[1]), float(sys.argv[2]), int(sys.argv[3])
square = [(0, 0), (0, 0.00036), (0.00018, 0.00036), (0.00018, 0)]
for _ in range(loops):
    for dlat, dlon in square:
        print(f"{lat + dlat:.6f},{lon + dlon:.6f}")
PY
echo $! > "$pid_file"
