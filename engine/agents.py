"""Multi-agent CLI integration: skill linking, non-interactive side chat templates, and outbox hooks.

Supports Antigravity (`agy`), Claude Code (`claude`), Codex (`codex`) and Kiro (`kiro-cli`)
out of the box, plus custom CLIs via `--chat-command`.
"""
import json
import os
from pathlib import Path
import shlex
import shutil

import paths

HOOK_MARKER = "simulator-companion-handoff"

AGENTS = {
    "agy": {
        "binary": "agy",
        "command": ["agy", "--dangerously-skip-permissions", "--disable-slash-commands", "-p", "{prompt}"],
        "skill_dir": lambda home: home/".gemini"/"config"/"skills",
        "config_root": lambda home: home/".gemini"/"config",
        "hook_kind": "antigravity",
    },
    "claude": {
        "binary": "claude",
        "command": ["claude", "-p", "--dangerously-skip-permissions", "{prompt}"],
        "read_only": ["claude", "-p", "--safe-mode", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
                      "--permission-mode", "dontAsk", "--no-chrome", "--no-session-persistence",
                      "--tools", "Read,Grep,Glob", "--", "{prompt}"],
        "skill_dir": lambda home: home/".claude"/"skills",
        "config_root": lambda home: home/".claude",
        "hook_kind": "claude",
    },
    "codex": {
        "binary": "codex",
        "command": ["codex", "exec", "--dangerously-bypass-approvals-and-sandbox",
                    "--skip-git-repo-check", "--ephemeral", "--color", "never", "-o", "{output}", "{prompt}"],
        "read_only": ["codex", "exec", "-s", "read-only", "--skip-git-repo-check", "--ephemeral",
                      "--ignore-user-config", "--ignore-rules", "--enable", "skip_host_skill_discovery",
                      "-c", 'approval_policy="never"', "-c", 'web_search="disabled"',
                      *[arg for feature in ("hooks", "plugins", "remote_plugin", "computer_use", "browser_use",
                                            "browser_use_external", "browser_use_full_cdp_access", "apps",
                                            "enable_mcp_apps", "request_permissions_tool", "multi_agent", "multi_agent_v2",
                                            "workspace_dependencies")
                        for arg in ("--disable", feature)],
                      "--color", "never", "-o", "{output}", "--", "{prompt}"],
        "skill_dir": lambda home: home/".codex"/"skills",
        "config_root": lambda home: home/".codex",
        "hook_kind": None,
    },
    "pi": {
        "binary": "pi",
        "command": ["pi", "--print", "--no-session", "--tools", "read,bash",  "{prompt}"],
        "read_only": ["pi", "--print", "--no-session", "--tools", "read", "--no-mcp", "--no-extensions",
                      "--no-approve", "--no-context-files", "--no-skills", "--no-prompt-templates", "{prompt}"],
        "skill_dir": lambda home: home/".pi"/"agent"/"skills",
        "config_root": lambda home: home/".pi"/"agent",
        "hook_kind": "pi",
    },
    "kiro-cli": {
        "binary": "kiro-cli",
        "command": ["kiro-cli", "chat", "--no-interactive", "--trust-all-tools", "--trust-workspace", "--wrap", "never", "{prompt}"],
        "skill_dir": lambda home: home/".kiro"/"skills",
        "config_root": lambda home: home/".kiro",
        "hook_kind": "kiro",
    },
}

ALIASES = {"antigravity": "agy", "kiro": "kiro-cli"}


def normalize(name):
    return ALIASES.get(name, name)


def command_for(name):
    spec = AGENTS.get(normalize(name))
    return list(spec["command"]) if spec else None


ASK_FIX = "Set chat.readOnlyCommand in companion.json to a trusted read-only CLI, or explicitly switch to Operate."
CHAT_MODES = ("ask", "operate")


def chat_agent(chat, main):
    return normalize(chat.get("agent") or main.get("agent") or "Agent")


def read_only_command(chat, agent, which=shutil.which):
    """Return (argv, neutral_cwd, error). A local override supplies its own read-only boundary."""
    override = "readOnlyCommand" in chat
    template = chat.get("readOnlyCommand") if override else AGENTS.get(normalize(agent), {}).get("read_only")
    if template is None and not override:
        return None, False, f"No built-in read-only command for {agent}. {ASK_FIX}"
    if (not isinstance(template, list) or not template or not all(isinstance(part, str) and "\0" not in part for part in template)
            or not template[0].strip() or template[0] in ("{prompt}", "{output}")):
        return None, False, f"chat.readOnlyCommand must be a nonempty argv array. {ASK_FIX}"
    executable = which(template[0])
    if not executable:
        return None, False, f"Read-only executable {template[0]!r} is not available. {ASK_FIX}"
    return [os.path.abspath(executable), *template[1:]], not override and normalize(agent) == "codex", None


def chat_settings(chat, main, which=shutil.which):
    agent = chat_agent(chat, main)
    command, neutral_cwd, error = read_only_command(chat, agent, which)
    mode = chat.get("mode", "ask")
    if mode not in CHAT_MODES:
        raise ValueError("chat.mode in companion.json must be 'ask' or 'operate'.")
    if mode == "operate" and chat.get("operateConfirmed") is not True:
        mode = "ask"  # Earlier versions could write Operate without asking the person.
    return mode, agent, command, neutral_cwd, error


def detect_default_agent(which=shutil.which, env=None):
    """Pick the active or first installed agent CLI so colleagues do not have to pass --agent."""
    env = os.environ if env is None else env
    if env.get("ANTIGRAVITY_CLI") or env.get("AGY_SESSION_ID"):
        return "agy"
    if env.get("CLAUDECODE") or env.get("CLAUDE_CODE_ENTRYPOINT"):
        return "claude"
    if env.get("CODEX_CI") or env.get("CODEX_THREAD_ID"):
        return "codex"
    if env.get("KIRO_SESSION_ID"):
        return "kiro-cli"
    if env.get("PI_CODING_AGENT"):
        return "pi"
    for candidate in AGENTS:
        if which(AGENTS[candidate]["binary"]):
            return candidate
    return "claude"


def detected_agents(home=None, which=shutil.which):
    home = Path(home or Path.home())
    found = []
    for name, spec in AGENTS.items():
        if which(spec["binary"]) or spec["config_root"](home).is_dir():
            found.append(name)
    return found


def _text_hook_command(script):
    quoted = shlex.quote(str(script))
    return f"f={quoted}; [ -f \"$f\" ] || exit 0; exec /usr/bin/python3 \"$f\" deliver # {HOOK_MARKER}"


def _json_hook_command(script):
    quoted = shlex.quote(str(script))
    return f"f={quoted}; [ -f \"$f\" ] || {{ printf '{{}}\\n'; exit 0; }}; exec /usr/bin/python3 \"$f\" deliver # {HOOK_MARKER}"


def install_agent(name, root=None, home=None):
    """Link the skill and install the outbox hook (where supported) for `name`. Returns status lines."""
    canonical = normalize(name)
    if canonical not in AGENTS:
        raise ValueError(f"Unknown agent {name!r}; supported: {', '.join(AGENTS)}.")
    root = Path(root or paths.ROOT).resolve()
    home = Path(home or Path.home())
    spec = AGENTS[canonical]
    notes = []

    skills = spec["skill_dir"](home)
    skills.mkdir(parents=True, exist_ok=True)
    link = skills/"simulator-companion"
    if link.is_symlink() or not link.exists():
        link.unlink(missing_ok=True)
        link.symlink_to(root)
        notes.append(f"skill ({canonical}): {link}")
    else:
        notes.append(f"skill ({canonical}): kept existing non-symlink {link}")

    script = root/"engine"/"chat"/"handoff.py"
    kind = spec["hook_kind"]
    if kind == "pi":
        target = home/".pi"/"agent"/"extensions"/"simulator-companion.ts"
        target.parent.mkdir(parents=True, exist_ok=True)
        source = root/"engine"/"simulator-companion.ts"
        if target.resolve() != source:
            target.symlink_to(source)
        notes.append(f"hook  ({canonical}): {target}")
    elif kind == "kiro":
        target = home/".kiro"/"hooks"/"simulator-companion-handoff.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        hook = {"version": "v1", "hooks": [{
            "name": "Simulator companion outbox",
            "trigger": "UserPromptSubmit",
            "action": {"type": "command", "command": _text_hook_command(script)},
            "timeout": 10,
        }]}
        target.write_text(json.dumps(hook, indent=2) + "\n", encoding="utf-8")
        notes.append(f"hook  ({canonical}): {target}")
    elif kind == "antigravity":
        target = home/".gemini"/"config"/"hooks.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        data = {}
        if target.is_file() and target.read_text(encoding="utf-8").strip():
            data = json.loads(target.read_text(encoding="utf-8"))
        data[HOOK_MARKER] = {
            "PreInvocation": [{"type": "command", "command": _json_hook_command(script), "timeout": 10}]
        }
        target.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        notes.append(f"hook  ({canonical}): {target}#{HOOK_MARKER}")
    elif kind == "claude":
        target = home/".claude"/"settings.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        data = {}
        if target.is_file() and target.read_text(encoding="utf-8").strip():
            data = json.loads(target.read_text(encoding="utf-8"))
        hooks = data.setdefault("hooks", {})
        entries = [g for g in hooks.get("UserPromptSubmit", [])
                   if not any(HOOK_MARKER in (h.get("command") or "") or str(script) in (h.get("command") or "")
                              for h in (g.get("hooks") or []))]
        entries.append({"hooks": [{"type": "command", "command": _text_hook_command(script), "timeout": 10}]})
        hooks["UserPromptSubmit"] = entries
        target.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        notes.append(f"hook  ({canonical}): {target}#hooks.UserPromptSubmit")
    else:
        notes.append(f"note  ({canonical}): use `companion outbox pull` in the main session to fetch side-chat items")
    return notes


def uninstall_all(root=None, home=None):
    root = Path(root or paths.ROOT).resolve()
    home = Path(home or Path.home())
    script = str(root/"engine"/"chat"/"handoff.py")
    removed = []

    for spec in AGENTS.values():
        link = spec["skill_dir"](home)/"simulator-companion"
        if link.is_symlink() and link.resolve() == root:
            link.unlink()
            removed.append(str(link))

    pi_hook = home/".pi"/"agent"/"extensions"/"simulator-companion.ts"
    if pi_hook.is_symlink() and pi_hook.resolve() == root/"engine"/"simulator-companion.ts":
        pi_hook.unlink()
        removed.append(str(pi_hook))

    kiro_hook = home/".kiro"/"hooks"/"simulator-companion-handoff.json"
    if kiro_hook.is_file() and (HOOK_MARKER in kiro_hook.read_text(encoding="utf-8") or script in kiro_hook.read_text(encoding="utf-8")):
        kiro_hook.unlink()
        removed.append(str(kiro_hook))

    agy_hooks = home/".gemini"/"config"/"hooks.json"
    if agy_hooks.is_file():
        try:
            data = json.loads(agy_hooks.read_text(encoding="utf-8"))
            if HOOK_MARKER in data:
                data.pop(HOOK_MARKER)
                agy_hooks.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
                removed.append(f"{agy_hooks}#{HOOK_MARKER}")
        except (OSError, ValueError):
            pass

    claude_settings = home/".claude"/"settings.json"
    if claude_settings.is_file():
        try:
            data = json.loads(claude_settings.read_text(encoding="utf-8"))
            groups = (data.get("hooks") or {}).get("UserPromptSubmit")
            if isinstance(groups, list):
                kept = [g for g in groups if not any(HOOK_MARKER in (h.get("command") or "") or script in (h.get("command") or "")
                                                     for h in (g.get("hooks") or []))]
                if len(kept) != len(groups):
                    data["hooks"]["UserPromptSubmit"] = kept
                    claude_settings.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
                    removed.append(f"{claude_settings}#hooks.UserPromptSubmit")
        except (OSError, ValueError):
            pass
    return removed


def doctor_summary(root=None, home=None, which=shutil.which):
    """Return `(any_skill_linked, lines)` describing installed agent integrations."""
    root = Path(root or paths.ROOT).resolve()
    home = Path(home or Path.home())
    script = str(root/"engine"/"chat"/"handoff.py")
    linked = []
    hooks = []
    for name, spec in AGENTS.items():
        link = spec["skill_dir"](home)/"simulator-companion"
        if link.is_symlink() and link.resolve() == root:
            linked.append(name)
        kind = spec["hook_kind"]
        try:
            if kind == "pi" and (home/".pi"/"agent"/"extensions"/"simulator-companion.ts").resolve() == root/"engine"/"simulator-companion.ts":
                hooks.append(name)
            elif kind == "kiro" and script in (home/".kiro"/"hooks"/"simulator-companion-handoff.json").read_text(encoding="utf-8"):
                hooks.append(name)
            elif kind == "antigravity" and script in json.dumps(json.loads((home/".gemini"/"config"/"hooks.json").read_text(encoding="utf-8")).get(HOOK_MARKER, {})):
                hooks.append(name)
            elif kind == "claude" and script in json.dumps((json.loads((home/".claude"/"settings.json").read_text(encoding="utf-8")).get("hooks") or {}).get("UserPromptSubmit", [])):
                hooks.append(name)
        except (OSError, ValueError):
            pass
    available = [name for name, spec in AGENTS.items() if which(spec["binary"])]
    return bool(linked), linked, hooks, available
