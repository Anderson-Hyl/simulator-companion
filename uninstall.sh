#!/bin/bash
# Remove the command, skill links and hooks that install.sh created. Workspaces, packs, the outbox
# and caches stay; their folders are printed at the end.
set -euo pipefail
root="$(cd "$(dirname "$0")" && pwd)"
link="$HOME/.local/bin/companion"
if [ -L "$link" ] && [ "$(readlink "$link")" = "$root/bin/companion" ]; then
    rm "$link"
    echo "removed $link"
fi
/usr/bin/python3 - "$root" <<'PY'
import sys
from pathlib import Path

root = Path(sys.argv[1])
sys.path.insert(0, str(root / "engine"))
import agents  # noqa: E402

for item in agents.uninstall_all(root=root):
    print(f"removed {item}")
PY
echo "Kept: ~/.local/share/simulator-companion, ~/.local/state/simulator-companion, ~/Library/Caches/simulator-companion"
