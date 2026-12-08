# Simulator companion

Test a feature or bug end to end on **iOS, iPadOS, and watchOS simulators** or **native macOS / Mac Catalyst apps** with an agent, without touching the project's git repository. The agent drives the real apps through an XCUITest driver and records evidence for every step; a person reviews it on a local page and asks a side chat about any run. Agents start from `SKILL.md`.

## Quickstart

### Install for your agent

Use a Mac with Xcode, the simulator runtime you want to test on, and Python 3.13 or newer with `os.waitid` on `PATH` (for example, Homebrew Python). The Python bundled with Xcode is not sufficient to run Companion. Install for the agent you already use (`agy`, `claude`, `codex`, `kiro-cli`, or `pi`):

```sh
git clone https://github.com/Anderson-Hyl/simulator-companion.git ~/Developer/simulator-companion
cd ~/Developer/simulator-companion
./install.sh --agents codex  # replace codex with your agent
export PATH="$HOME/.local/bin:$PATH"
companion doctor
```

The installer links the `companion` command and the Simulator Companion skill, and installs the outbox integration where supported. Without `--agents`, it detects agent installations automatically. If your agent launches in a new shell, make sure that shell also has `~/.local/bin` on its `PATH`.

### Ask your agent to test a feature

Start a new agent session in **your app's repository**, not in the Simulator Companion checkout. For Codex, run `codex` from that directory. Then ask:

> Use Simulator Companion to verify that changing a setting persists after relaunch. Show me the cases you plan to run first. Once I approve them, run the tests on an iPhone simulator and open the results page.

The agent inspects the app and available targets, creates a workspace outside the app repository, and writes the case catalog and any scripts it needs. After you approve the cases, it runs them and links the local report and screenshots. It asks you to step in when it needs something it can't supply, such as signing into a test account. You don't have to create a workspace or write a test script yourself.

If Codex's sandbox blocks access to CoreSimulator, ask Codex for the workspace and case IDs. Once you've approved the cases, run `companion run <workspace> <case>` from your regular Terminal with the same Companion workspace settings. This runs the approved case without disabling the agent's sandbox.

The results page listens on `127.0.0.1`. If your agent's sandbox blocks the listener, approve its request to open the page, or run `companion open <workspace>` from your terminal. The agent can give you the workspace name and saved report even when it can't open the page.

See [Commands](#commands) for manual use and troubleshooting.

## How Companion runs tests

Choose the runner by what the case proves. A pack can test a component headlessly (for example a renderer or service) without a simulator or foreground window. Use the native driver for claims about the installed app, such as window focus, embedding, or device interaction. Keep the engine project-independent: fixture construction, page routes, selectors, browser choice and business assertions belong to the workspace or app pack. See [case methods](references/catalog.md) and [pack hooks](references/packs.md).

## Where things live

| what | where |
| --- | --- |
| engine (this repository) | `engine/` runner, driver, page, side chat; `bin/companion`; `templates/`; `references/` |
| app packs, one per app | `~/.local/share/simulator-companion/packs/<name>/` |
| workspaces, one per feature or bug (feature pack in `pack/`) | `~/.local/share/simulator-companion/workspaces/<name>/` |
| outbox, hook state, target locks | `~/.local/state/simulator-companion/` |
| learned cover decisions, shared by every project using the app | `~/.local/share/simulator-companion/learned-coverings.json` |
| driver builds & CoW sandboxes | `~/Library/Caches/simulator-companion/` (`drivers/`, `sandboxes/`) |

`COMPANION_DATA`, `COMPANION_STATE` and `COMPANION_CACHE` move those roots.

A case run boots its selected shut-down simulators before attaching the drivers; it never shuts them down. Booting starts their apps fresh. Set `"bootSimulators": false` in `companion.json` or `COMPANION_BOOT_SIMULATORS=0` when the current state must be preserved.

## Cover recovery

During setup the runner can dismiss identified overlays or presentations using recognized controls such as Back, Close, or Cancel. It leaves ordinary screens, permission prompts, and acknowledgments such as OK alone; OK could confirm an action. On destructive prompts it only chooses a recognized dismissal. A learned dismissal is rechecked before use (`COMPANION_LEARN_COVERS=0` disables learning). Declared app-pack coverings still win; use `keepCoverings: true` when a setup deliberately starts in a sheet.

Each run keeps its own `catalog.snapshot.json`. Historical case details and coverage use that snapshot, not later edits to the workspace. In a mixed catalog, Run all covers the current mode only; the summary lists automated cases excluded by mode separately from failures. **Original run report** serves the saved `runs/<run>/report.md`. **Export reviewed report** downloads a separately named Markdown report with the run ID, export time, and current human decisions alongside the machine verdicts. Older runs without a snapshot are labeled; missing expectations are not reconstructed from the current catalog.

## Side chat

**Ask** is the default and stays unavailable when no read-only adapter is installed. It can answer from run evidence and propose changes for a person to preview and apply. **Operate** requires confirmation and can edit workspace files and drive live targets. Companion blocks local agent subprocess writes to the configured app repositories and the engine; it reports concurrent changes without reverting them.

**Agent repair** is off by default, independently of side chat. Enable it for one run in the page or with `companion run --agent-repair`. It allows the configured agent to inspect evidence and drive live test targets during setup.

The page runs locally, but the configured agent may send context to its provider. Use disposable test accounts. Keep credentials out of catalogs and notes; use `textEnv` with a `COMPANION_INPUT_…` variable. Companion passes these values to the driver over stdin, not through agent or pack environments. New timelines and snapshots omit typed payloads, but screenshots, accessibility trees, and Xcode or pack logs can still expose them. See [side chat configuration](references/side-chat.md) and the [page guide](references/page.md).

## Commands

```
companion workspaces | new | bind | open | stop | cases | run | env | sandbox | outbox | covers | new-pack | doctor
```

- `companion sandbox <ws> [status|create|env|diff|save-patch|apply|reset|clean]` manages an external APFS Copy-on-Write build sandbox so test-only patches never touch the host repository or its `.git/worktrees`.
- `companion outbox pull` delivers pending side-chat items in CLIs without a prompt hook (such as `codex`).
- `companion --help` lists all options.
- `./uninstall.sh` removes the command, skill links, and Companion hooks. It leaves workspaces, packs, caches, and unrelated hooks in place.

## Tests

XcodeGen is only needed when changing `engine/driver/project.yml`.

```sh
python3 -m unittest discover -s tests     # engine: runner, sandboxes, multi-agent hooks, side chat, CLI
node --test tests/*.test.mjs              # the page's Markdown renderer
```
