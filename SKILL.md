---
name: simulator-companion
description: Verify a feature or bug end to end on iOS, iPadOS, watchOS simulators, or native macOS / Mac Catalyst apps, without touching the host git repository. Covers an external workspace, a fixed case catalog, an external APFS Copy-on-Write build sandbox for test-only patches, an XCUITest driver for any installed app, a local page with step-by-step evidence, and a read-only Ask side chat with reviewable companion script proposals and an outbox to the main session. Use when asked to run, automate, reproduce or review app behaviour on simulators or macOS, to write or extend UI/E2E test cases, or to open the companion page.
---

# Simulator companion

An agent drives the real apps on simulators (iOS, iPadOS, watchOS) or on the macOS host and records evidence for every step; a person reviews it on a local page and can ask the side chat about any run.

- **Engine** (this folder, installed once): runner, XCUITest drivers (`PhoneDriver`, `WatchDriver`, `MacDriver`), page, side chat, outbox, sandbox manager. `companion` is its command line.
- **Pack** (optional, two layers): the **app pack** holds what every feature reuses (navigation, sign-in, log probes, covering screens) in `~/.local/share/simulator-companion/packs/<name>/`; a workspace's **feature pack** (`<workspace>/pack/`) holds only this feature's procedures and probes and is searched first. See `references/packs.md`.
- **Workspace** (one per feature or bug): `companion.json`, `catalog.json`, the brief, runs, saved patches, and the chat, in `~/.local/share/simulator-companion/workspaces/<name>/`.

## Leave the host repository untouched

- Workspaces, packs, driver builds (`~/Library/Caches/simulator-companion/drivers/`), sandboxes (`~/Library/Caches/simulator-companion/sandboxes/`), logs and screenshots all live outside the project. Never write them into the host repository.
- Prefer evidence the app already gives: the accessibility tree, screenshots, its logs (`log stream` filtered by subsystem), files in its containers.
- **Test-only app changes:** if a case can only be judged with test-only app changes (extra logs, a simulator workaround), say so and ask, then create an external sandbox instead of modifying the host checkout or creating a `git worktree`:
  ```sh
  companion sandbox <name> create
  eval "$(companion sandbox <name> env)"   # exports SANDBOX_ROOT, SANDBOX_PROJECT, SANDBOX_DERIVED_DATA
  ```
  The sandbox is an APFS Copy-on-Write clone with a standalone `.git` (`alternates` to the host object store). Build from `"$SANDBOX_PROJECT"` with `-derivedDataPath "$SANDBOX_DERIVED_DATA"`, save reusable patches with `companion sandbox <name> save-patch <file.patch>`, and clean up with `companion sandbox <name> clean`. The host working tree and `.git/worktrees` stay completely untouched.
- **Shared targets:** a run boots the selected shut-down simulators automatically; it never shuts them down. Booting starts their apps fresh, so set `bootSimulators: false` or `COMPANION_BOOT_SIMULATORS=0` when the current state must be preserved. Say so before reinstalling or terminating an app, or before shutting a simulator down: each ends whatever is in progress there. For **macOS** targets, warn the user before starting a run: `MacDriver` activates the app's window and drives the host mouse and keyboard.

## Workflow

When asked to test a feature, produce the first case catalog in that turn. Use the request, feature diff, existing requirements, tests and app pack; do not ask the person to restate information available there. Draft sourced cases before waiting for a device, build, or approval. Distinguish confirmed expectations from inferred ones and ask only about unresolved product decisions. Approval freezes the catalog for execution; it is not a prerequisite for drafting it.

1. **Check the installation:** `companion doctor`. If `companion` is missing, run `./install.sh` in this folder.
2. **Choose the least disruptive target for each claim.** If the real component can run without host UI (a renderer, service, or isolated browser surface), use the pack's `headless.py` and catalog `method: headless` for those assertions. Keep actual app embedding, focus and native input as separate native smoke cases. Do not switch to desktop input when a headless run fails. Ask before a native macOS smoke; with consent select it explicitly using `COMPANION_NATIVE_SMOKE=1 companion run <workspace> <case>`. Projects without a headless path continue to use their declared targets.

   **Targets:**
   - For iPhone + Apple Watch: `xcrun simctl list pairs`.
   - For iPhone or iPad alone: `xcrun simctl list devices available`. Use a light simulator model; the run boots it if it is shut down.
   - For macOS: ensure Accessibility permission is granted to your terminal/IDE (`System Settings -> Privacy & Security -> Accessibility`; `companion doctor <ws>` checks it).
3. **The app:** build and install it on those simulators (or build the macOS `.app` into `$SANDBOX_DERIVED_DATA`) using the project's usual way (slow builds in the background). Note anything test-only about the build.
4. **Workspace:**
   ```sh
   companion new <name> --project <repository> --title "<feature · ticket>" \
     [--phone <udid>] [--ipad <udid>] [--ios <udid>] [--watch <udid>] \
     [--phone-bundle <id>] [--ipad-bundle <id>] [--ios-bundle <id>] [--watch-bundle <id>] [--mac-bundle <id>] \
     [--target <side>=<platform>:<bundleId>] [--pack <pack>] [--agent agy|claude|codex|kiro-cli|pi] --session <this session's ID>
   ```
   `--agent` defaults to the active/detected CLI; `--session` binds the outbox to this session (`companion bind <name> --session <ID>` rebinds later).
5. **Brief:** fill in `context/main-session.md`: what is under test, the build, the targets, app facts, decisions. The side chat reads it every turn along with a list of files that changed after it.
6. **Cases:** write `catalog.json` (`references/catalog.md`). Every case names its source. Once a person approves the list it is fixed for the run: report a wrong case, never edit, skip or weaken it.
Before publishing a case as runnable, translate each material prerequisite into an executable setup. Discover the path yourself from the project's launch/fixture code, existing app pack and current foreground tree. For a missing test document/account/project, construct an isolated fixture and verify it; never substitute a real user's active work. A pack can prepare the environment before attach (`prepare-environment.sh`). For page navigation declare the expected content separately from the enclosing page identity. Discover reusable paths once per app in the bound pack's `navigation.json`, not separately in every case; use case-local `readiness.routes` only for scenario-specific transitions. A named goal or starting page can also be reached via its exact platform tab without listing every possible starting screen (`references/catalog.md`): identify the current page or specific overlay, take one verified action, read the new tree, and continue. A check that only waits for the destination does not construct it. When authorized, exercise setup from outside the goal before running the business step. If it fails, inspect the run's tree, screenshots and driver failure (including XCTest result), safely explore the next transition in the test fixture, record it and retry the representative setup; ask only for missing permissions, destructive choices or unavailable prerequisites. Keep the original business assertion unchanged.

7. **Pack:** only when checks need more than accessibility markers. Reuse or extend the app's pack (`companion new-pack <name>` for a new app); put actions only this feature needs in its feature pack (`companion new-pack --workspace <workspace>`). See `references/packs.md`.
8. **Run:** `companion open <name>` prints the page's address; give it to the person. They run and review cases there. Use **Stop run** whenever an active run needs to be cancelled cleanly: it cancels the runner's current work, runs teardown, records `NOT_RUN` for remaining cases, writes `report.md`, and releases target locks while keeping persistent simulator drivers attached. A client using `POST /api/stop` sends `{"run":"<activeRun from /api/runs>"}` so a stale control cannot cancel a newer run. To run without the page: `companion run <name> <case> ...` (prints the run folder and the report).
9. **Side chat and outbox:** use **Ask** for page and evidence questions. The person previews and applies its feature-pack or catalog proposals on the page; the main session receives an outbox item. Switch to **Operate** explicitly only for live targets or direct companion edits. Items arrive with the person's next hooked message (`agy`, `claude`, `kiro-cli`, `pi`), or via `companion outbox --session <ID> pull` for hookless setups. Show each, ask, and record the decision with a reason: `companion outbox --session <ID> mark <item> approved|rejected --note "<reason>"`; after doing an approved item, `mark <item> done --note "<what changed>"`.
10. **Report:** verdicts with evidence paths, and what the run did not exercise.

## Ground rules

- **Keep Ask read-only.** Use the page's saved context and evidence. Do not try to run tools, change files, or drive targets through Ask. Use its proposal cards for companion edits; repository work and brief updates belong to the main session. Automatic Agent repair uses `chat.command` independently of the chat mode.
- **Build the scenario, not just check it.** Every setup step checks its precondition. When it is missing, find the specific cause and rebuild the scenario with a known, safe action. Agent repair is off by default. Only with the person's explicit consent for that run, select **Allow agent repair for next run** or use `companion run --agent-repair`. If deterministic setup or a case's first step is `BLOCKED`, the configured agent can inspect the evidence and drive attached test targets to build the starting state before the runner re-verifies once. The page shows it as an **Agent repair** stage that the person can end with **Skip agent repair**. BLOCKED is for causes and screens that remain unrecognized or unsafe; the runner then captures every screen and tree.
- **A case owns its scene.** Declare `teardown` for every case whose steps start a recording, open a document, enable edit mode or create disposable data. Cleanup runs after any verdict and after a stop request, so a blocked case cannot leave state that blocks the next one. Treat leftover app state as a scene to construct, never as an external prerequisite: `ExternalPrerequisite(reason, scope=...)` is only for `hardware`, `credentials`, `permissions`, `host` or `fixture`, and an exit code 5 without one of those scopes is repaired instead.
- **Protect test data.** Use disposable accounts and fixtures. Don't put passwords or tokens in the catalog, brief, logs, or chat; use runtime `textEnv` with a `COMPANION_INPUT_…` variable for catalog-driven input. Review evidence before sharing it with a person or an agent provider.
- **Locale & identifier discipline:** Prefer language-independent accessibility `identifier` values over localized `label` strings in catalogs and packs, and check the live simulator's active UI language before hardcoding localized labels.
- If multiple cases share a setup that cannot identify the foreground page, inspect the first blocked case's screenshot, accessibility tree and logs before running more cases. The engine resolves identified overlays and sheets with recognized dismissals during setup; declared app-pack coverings take precedence. It rechecks learned dismissals and does not guess when controls are unknown or a permission prompt needs a decision. Put only app-specific covering controls the resolver cannot recognize in the app pack's `navigation.json`. A setup that deliberately starts in a sheet uses `keepCoverings: true`; use `clearCoverings` only to force declared rules. Report an unavailable external prerequisite with `ExternalPrerequisite` rather than asking the repair agent to navigate around it. Verify the mechanism on a representative setup before the batch. Never change a case's expected result to get past setup.
- **Act only on what is on screen.** Decide and tap/click only on elements wholly inside the active window (`reveal`, `exists` with `onScreen`).
- **Fix the mechanism, not the case.** When a step fails on one screen, change the rule that let it fail, so it holds on every screen.
- **No masking.** No sleeps to hide timing failures, no retrying until green. After 3 fix rounds, hand the case to a person with its evidence.
- **Screenshot evidence without desktop capture:** for a visual headless case, have the pack write the tested renderer's PNG to `COMPANION_SCREENSHOT_PATH` before it closes. Keep the structured assertions independent: preserve the image on pass or failure; use it for human review only if other evidence is inconclusive. A nonvisual test or an unavailable renderer may have no screenshot; state that gap instead of launching the foreground app or taking a desktop screenshot. Native UI runs normally capture the involved targets after business steps.
- **Verdicts:** PASS, every check matched; FAIL, a check saw the wrong outcome; BLOCKED, a prerequisite or action failed, so the outcome is unknown; UNVERIFIED, a person must review the evidence; NOT_RUN, the run stopped first. Screenshots are evidence for review, not verdicts.

## By hand

Works on a new workspace before its first case: only `targets` must be declared.

```sh
eval "$(companion env <name>)"; "$E2E_CONNECT"
"$COMPANION_ENGINE/drive.sh" "$COMPANION_PRIMARY_SIDE" '{"action":"tree"}'   # or any side in $COMPANION_SIDES
"$COMPANION_ENGINE/shot.sh" phone /tmp/phone.png
```

Protocol and actions: `references/driver-protocol.md`. Known traps: `references/pitfalls.md`. Page: `references/page.md`. Side chat and outbox: `references/side-chat.md`.

## Cleaning up

`companion stop <name>`, `companion sandbox <name> clean` (if a sandbox was created), then delete the workspace folder. Driver builds are in `~/Library/Caches/simulator-companion/drivers/<target keys>/`; the driver's runner apps on simulators are `dev.simulator-companion.*` (`xcrun simctl uninstall <udid> <bundle>`).
