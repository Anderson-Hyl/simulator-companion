#!/bin/bash
# Install the simulator companion for this user. Touches no project.
#   install.sh [--agents agy,claude,codex,kiro]
#   install.sh [--also claude,codex]   (backward-compatible: installs kiro-cli plus listed agents)
set -euo pipefail
root="$(cd "$(dirname "$0")" && pwd)"
agents_arg=""
also_arg=""
while [ $# -gt 0 ]; do
    case "$1" in
        --agents) agents_arg="${2:-}"; shift 2 ;;
        --also) also_arg="${2:-}"; shift 2 ;;
        *) echo "Usage: $0 [--agents agy,claude,codex,kiro] [--also claude,codex]" >&2; exit 2 ;;
    esac
done

PYTHONPATH="$root/engine" python3 -c 'import sys, paths; sys.exit(None if paths.runtime_supported() else paths.PYTHON_REQUIREMENT)'
/usr/bin/python3 -c 'import sys; sys.exit(sys.version_info < (3, 9))' ||
    { echo "The hook needs /usr/bin/python3 3.9 or newer (Xcode's command line tools)." >&2; exit 1; }
xcrun simctl help >/dev/null 2>&1 || { echo "Install Xcode and select it with xcode-select." >&2; exit 1; }

mkdir -p "$HOME/.local/bin"
ln -sfn "$root/bin/companion" "$HOME/.local/bin/companion"
echo "command: ~/.local/bin/companion"
case ":$PATH:" in *":$HOME/.local/bin:"*) ;; *) echo "  add ~/.local/bin to PATH" ;; esac

/usr/bin/python3 - "$root" "$agents_arg" "$also_arg" <<'PY'
import sys
from pathlib import Path

root = Path(sys.argv[1])
agents_arg, also_arg = sys.argv[2], sys.argv[3]
sys.path.insert(0, str(root / "engine"))
import agents  # noqa: E402

if agents_arg:
    chosen = [a.strip() for a in agents_arg.split(",") if a.strip()]
elif also_arg:
    chosen = ["kiro-cli"] + [a.strip() for a in also_arg.split(",") if a.strip()]
else:
    chosen = agents.detected_agents() or ["claude"]

seen = []
for name in chosen:
    canonical = agents.normalize(name)
    if canonical not in seen:
        seen.append(canonical)
        for line in agents.install_agent(canonical, root=root):
            print(line)
PY

data_home="${COMPANION_DATA:-${XDG_DATA_HOME:-$HOME/.local/share}/simulator-companion}"
state_home="${COMPANION_STATE:-${XDG_STATE_HOME:-$HOME/.local/state}/simulator-companion}"
cache_home="${COMPANION_CACHE:-$HOME/Library/Caches/simulator-companion}"
mkdir -p "$data_home/workspaces" "$data_home/packs" \
         "$state_home/handoff" "$state_home/locks" \
         "$cache_home/drivers" "$cache_home/sandboxes"
echo "Next: companion doctor"
