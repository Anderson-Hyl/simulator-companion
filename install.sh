#!/bin/bash
# Install the simulator companion for this user. Touches no project.
#   install.sh [--also claude,codex]
set -euo pipefail
root="$(cd "$(dirname "$0")" && pwd)"
also=""
if [ "${1:-}" = --also ]; then also="${2:-}"; fi

/usr/bin/python3 -c 'import sys; sys.exit(sys.version_info < (3, 9))' ||
    { echo "The hook needs /usr/bin/python3 3.9 or newer (Xcode's command line tools)." >&2; exit 1; }
xcrun simctl help >/dev/null 2>&1 || { echo "Install Xcode and select it with xcode-select." >&2; exit 1; }

mkdir -p "$HOME/.local/bin"
ln -sfn "$root/bin/companion" "$HOME/.local/bin/companion"
echo "command: ~/.local/bin/companion"
case ":$PATH:" in *":$HOME/.local/bin:"*) ;; *) echo "  add ~/.local/bin to PATH" ;; esac

link_skill() {
    mkdir -p "$1"
    ln -sfn "$root" "$1/simulator-companion"
    echo "skill: $1/simulator-companion"
}
link_skill "$HOME/.kiro/skills"
for name in ${also//,/ }; do
    case "$name" in
        claude) link_skill "$HOME/.claude/skills" ;;
        codex) link_skill "$HOME/.codex/skills" ;;
        *) echo "Unknown agent $name; link $root into its skills folder by hand." >&2 ;;
    esac
done

# The hook runs on every prompt of every kiro-cli session. It stays quiet for sessions without an
# outbox, and exits 0 when the engine has been moved or removed, so it can never block a prompt.
mkdir -p "$HOME/.kiro/hooks"
/usr/bin/python3 - "$root/engine/chat/handoff.py" "$HOME/.kiro/hooks/simulator-companion-handoff.json" <<'PY'
import json, shlex, sys
script, target = sys.argv[1], sys.argv[2]
command = f"f={shlex.quote(script)}; [ -f \"$f\" ] || exit 0; exec /usr/bin/python3 \"$f\" deliver"
hook = {"version": "v1", "hooks": [{"name": "Simulator companion outbox", "trigger": "UserPromptSubmit",
                                    "action": {"type": "command", "command": command}, "timeout": 10}]}
with open(target, "w") as stream:
    json.dump(hook, stream, indent=2)
    stream.write("\n")
print("hook: " + target)
PY

mkdir -p "$HOME/.local/share/simulator-companion/workspaces" "$HOME/.local/share/simulator-companion/packs" \
         "$HOME/.local/state/simulator-companion/handoff"
echo "Next: companion doctor"
