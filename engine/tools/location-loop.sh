#!/bin/bash
# Feed a simulator a slow walking loop (about 20 m square) so location updates keep arriving.
# A fixed `simctl location set` sends one update; apps that need a fresh fix (for example one under
# 5 s old) then stall. Default centre: central Helsinki.
# Usage: location-loop.sh <udid> [lat] [lon] [loops]
set -euo pipefail
lat="${2:-60.16990}"; lon="${3:-24.93840}"; loops="${4:-150}"
python3 - "$lat" "$lon" "$loops" <<'PY' | xcrun simctl location "$1" start --speed=1.2 --interval=1 -
import sys
lat, lon, loops = float(sys.argv[1]), float(sys.argv[2]), int(sys.argv[3])
square = [(0, 0), (0, 0.00036), (0.00018, 0.00036), (0.00018, 0)]
for _ in range(loops):
    for dlat, dlon in square:
        print(f"{lat + dlat:.6f},{lon + dlon:.6f}")
PY
