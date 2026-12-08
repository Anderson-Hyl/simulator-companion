# Side chat and outbox

The page's side chat is one conversation per workspace, not a second main session or a CLI session fork. The header shows its mode. Switching is explicit and confirmed and is blocked during a run or an answer. **Stop** cancels the current chat turn, not the run.

## Ask and Operate

- **Ask** is read-only. It answers page questions from the [page guide](page.md) and can read the brief, evidence, catalog, scripts and project code. It cannot edit files, acquire target locks, or drive simulators or macOS. The target wrapper refuses Ask even for `--boot`. Use a proposal for a companion change, or send the answer to the main session for repository work.
- **Operate** can edit companion scripts and the catalog and drive targets, and the page warns about it. Use `engine/chat/simulators.sh` for target actions; it attaches UI drivers and takes the per-target locks for the turn. Exit status 3 means a target is busy, 4 means a simulator is shut down, and 5 means drivers are still attaching. A macOS subprocess policy denies local agent writes to the engine, configured repository roots, and shared Git metadata. The guard compares tracked and non-ignored file metadata and Git index entries without running checkout filters. It reports concurrent changes without attempting to attribute or revert them. It does not inspect the contents of registered submodules; list a submodule as a separate repository if its changes need to be reported. This is not a sandbox for external services or tools running outside the local process.
- **Agent repair** is independently opt-in for each run. It uses the configured Operate command under the same repository write protection, even if the side chat remains in Ask.

The workspace's `companion.json` stores `chat.mode` (`ask` or `operate`), `chat.agent`, and `chat.command` (Operate). Ask is the default and never falls back to Operate. The page records `chat.operateConfirmed` when a person confirms the switch to Operate; old workspaces without this confirmation stay in Ask. `companion doctor <workspace>` warns if the read-only adapter cannot be resolved. Install its CLI, configure `chat.readOnlyCommand`, or explicitly choose Operate if Ask is unavailable.

**Built-in Ask adapters** in `engine/agents.py`: Pi exposes only its `read` tool and disables extensions/MCP; Claude Code exposes only `Read`, `Grep`, and `Glob`, with customizations and MCP disabled; Codex uses a read-only sandbox, no approval escalation, a neutral working directory, and disables hooks and non-sandboxed integrations. Its Code Mode uses the same Codex sandbox and approval policy for edits and shell commands. Use CLI versions that support these protections; managed agent settings are part of the local trust boundary. Kiro and Antigravity have no built-in read-only adapter.

Manual check on Codex 0.172.0: Code Mode read a workspace sentinel; direct edits and shell writes to disposable workspace, temporary, repository, worktree and home canaries were denied. A separate macOS sandbox check also denied loopback and simulator/window-server IPC. These checks require an installed CLI and are not part of the test suite.

`chat.readOnlyCommand` optionally overrides the built-in Ask adapter, even for a supported CLI. It is a local, trusted executable or wrapper responsible for imposing its own read-only boundary. The engine checks argv and executable availability, not what an arbitrary executable does. Both commands are argv arrays, not shell strings. An exact `{prompt}` token receives the prompt (otherwise it is appended); an optional exact `{output}` token receives the final answer file path instead of reading stdout for the answer. `companion new … --agent <name> --chat-command '["cli", "{prompt}"]'` sets a custom Operate adapter.

## Context and proposals

The page is local; an agent provider may be remote. Use disposable test accounts and do not put secrets in prompts, briefs, catalog literals, or pack logs. Agent subprocesses do not inherit `COMPANION_INPUT_…` variables. New run timelines and snapshots do not contain literal driver input, but target screenshots, accessibility trees, and Xcode or pack logs may still expose it. Review old reports before sharing them.

Each turn starts a fresh non-interactive process. The prompt points to the engine's context file: mode instructions, the page guide in Ask, the main session's brief (`context/main-session.md`), newer workspace/pack files and recent engine commits (only Operate inspects the engine worktree's Git status), the Outbox decisions, workspace layout, recent runs and referenced `[run … · case … · step …]` evidence, and the conversation so far. Long histories are summarized with the same mode's command. **Context used** shows the saved manifest for each answer rather than today's workspace state. The answer is Markdown; cited evidence filenames in backticks can become links or screenshot thumbnails.

Ask may suggest one `companion-proposals` fenced JSON block with a summary and changes (`path`, `reason`, full replacement `content`). The page shows cards, not the raw block. Invalid blocks are ignored with a note. Only `pack/**` in the workspace feature pack and that workspace's `catalog.json` are eligible. The shared app pack, repositories, engine, brief, chat state and symlinks are excluded. The model never applies a proposal.

Preview the full content, then **Apply** or **Reject** each change. Apply checks that the run and answer are idle, the workspace is bound to a main session, and the file has not changed. Catalog changes require extra confirmation. Apply atomically replaces the file and saves previous bytes (or an absent-file receipt) in `.chat/backups/`; the proposal and its status live in `.chat/proposals/`. The main session gets a `companion-change` Outbox item. Reject marks the proposal without touching the target or Outbox. If the page reports that publication was interrupted or the Outbox could not be recorded, check the file and Outbox before editing again; the page will not replay the write.

## Outbox

**Send to main session** sends an answer to the bound session. Operate can also add findings and questions for that session. The Outbox is append-only under `~/.local/state/simulator-companion/handoff/` by default. Bind it with `companion bind <workspace> --session <id>`; the page shows the target and when the session was last seen.

Installed prompt hooks (`agy`, `claude`, `kiro-cli`, interactive `pi`) deliver pending items with the person's next message; existing Pi sessions may need `/reload` after installing. For hookless CLIs (`codex`) or manual delivery, use `companion outbox --session <id> pull`. An idle session cannot be woken. Show each item to the person and record the decision and reason, which the side chat reads on the next turn:

```sh
companion outbox --session <id> mark <item> approved|rejected --note "<reason>"
companion outbox --session <id> mark <item> done --note "<what changed>"
```
