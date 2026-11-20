---
name: simulator-companion
description: Verify a feature or bug end to end on the iOS simulator, alone or paired with a watchOS simulator, without touching the project. Covers a workspace outside the repository, a fixed case catalog, an XCUITest driver for any installed app, a local page with step-by-step evidence, and a side chat whose findings come back to the main session through an outbox. Use when asked to run, automate, reproduce or review app behaviour on simulators, to write or extend simulator test cases, or to open the companion page.
---

# Simulator companion

An agent drives the real apps on simulators and records evidence for every step; a person reviews it on a local page and can ask the side chat about any run.

- **Engine** (this folder, installed once): runner, XCUITest driver, page, side chat, outbox. `companion` is its command line.
- **Pack** (one per app, optional): probes, procedures and app facts, in `~/.local/share/simulator-companion/packs/<name>/`. See `references/packs.md`.
- **Workspace** (one per feature or bug): `companion.json`, `catalog.json`, the brief, runs and the chat, in `~/.local/share/simulator-companion/workspaces/<name>/`.

## Leave the project untouched

- Workspaces, packs, driver builds (`~/Library/Caches/simulator-companion/`), logs and screenshots all live outside the project. Never write them into the repository.
- Prefer evidence the app already gives: the accessibility tree, screenshots, its logs (`log stream` filtered by subsystem), files in its containers.
- If a case can only be judged with test-only app changes (extra logs, a simulator workaround), say so and ask. Make them in a separate worktree of the project, never in the person's checkout, and never commit them.
- The simulators are shared. Say so before reinstalling or terminating an app, or booting or shutting down a simulator: each ends whatever is in progress there.

## Workflow

1. **Check the installation:** `companion doctor`. If `companion` is missing, run `install.sh` in this folder.
2. **Simulators:** `xcrun simctl list pairs` for a phone with a watch, else `xcrun simctl list devices`. Use a light iPhone model. Ask before booting.
3. **The app:** build and install it on those simulators the project's usual way (slow builds in the background). Note anything test-only about the build.
4. **Workspace:**
   ```sh
   companion new <name> --project <repository> --title "<feature · ticket>" \
     --phone <udid> [--watch <udid>] --phone-bundle <id> [--watch-bundle <id>] [--pack <pack>] --session <this session's ID>
   ```
   `--session` binds the outbox to this session; later, `companion bind <name> --session <ID>`.
5. **Brief:** fill in `context/main-session.md`: what is under test, the build, the simulators, app facts, decisions. The side chat reads it every turn, plus every file that changed after it.
6. **Cases:** write `catalog.json` (`references/catalog.md`). Every case names its source. Once a person approves the list it is fixed for the run: report a wrong case, never edit, skip or weaken it.
7. **Pack:** only when checks need more than accessibility markers: `companion new-pack <name>` (`references/packs.md`), or reuse the app's existing pack.
8. **Run:** `companion open <name>` prints the page's address; give it to the person. They run and review cases there. To run without the page: `companion run <name> <case> ...` (prints the run folder and the report).
9. **Outbox:** side chat items arrive with the person's next message, through the hook. Show each, ask, and record the decision with a reason: `companion outbox --session <ID> mark <item> approved|rejected --note "<reason>"`; after doing an approved item, `mark <item> done --note "<what changed>"`.
10. **Report:** verdicts with evidence paths, and what the run did not exercise.

## Ground rules

- **Build the scenario, not just check it.** Every setup step checks its precondition. When it is missing, find the specific cause and rebuild the scenario with a known, safe action. BLOCKED is for causes and screens you do not recognise; the runner then captures every screen.
- **Act only on what is on screen.** Decide and tap only on elements wholly inside the window (`reveal`, `exists` with `onScreen`).
- **Fix the mechanism, not the case.** When a step fails on one screen, change the rule that let it fail, so it holds on every screen.
- **No masking.** No sleeps to hide timing failures, no retrying until green. After 3 fix rounds, hand the case to a person with its evidence.
- **Verdicts:** PASS, every check matched; FAIL, a check saw the wrong outcome; BLOCKED, a prerequisite or action failed, so the outcome is unknown; UNVERIFIED, a person must review the evidence; NOT_RUN, the run stopped first. Screenshots are evidence for review, not verdicts.

## By hand

```sh
eval "$(companion env <name>)"; "$E2E_CONNECT"
"$COMPANION_ENGINE/drive.sh" phone '{"action":"tree"}'
"$COMPANION_ENGINE/shot.sh" phone /tmp/phone.png
```

Protocol and actions: `references/driver-protocol.md`. Known traps: `references/pitfalls.md`. Side chat and outbox: `references/side-chat.md`.

## Cleaning up

`companion stop <name>`, then delete the workspace folder. Driver builds are in `~/Library/Caches/simulator-companion/drivers/<simulator UDIDs>/`; the driver's runner apps on the simulators are `dev.simulator-companion.*` (`xcrun simctl uninstall <udid> <bundle>`).
