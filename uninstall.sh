#!/bin/bash
# Remove the command, skill links and hook that install.sh created. Workspaces, packs, the outbox and
# driver builds stay; their folders are printed at the end.
set -euo pipefail
root="$(cd "$(dirname "$0")" && pwd)"
remove_link() {
    if [ -L "$1" ] && [ "$(readlink "$1")" = "$2" ]; then rm "$1"; echo "removed $1"; fi
}
remove_link "$HOME/.local/bin/companion" "$root/bin/companion"
for skills in "$HOME/.kiro/skills" "$HOME/.claude/skills" "$HOME/.codex/skills"; do
    remove_link "$skills/simulator-companion" "$root"
done
hook="$HOME/.kiro/hooks/simulator-companion-handoff.json"
if [ -f "$hook" ] && grep -qF "$root/engine/chat/handoff.py" "$hook"; then rm "$hook"; echo "removed $hook"; fi
echo "Kept: ~/.local/share/simulator-companion, ~/.local/state/simulator-companion, ~/Library/Caches/simulator-companion"
