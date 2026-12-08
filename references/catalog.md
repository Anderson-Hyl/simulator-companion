# Catalog (`catalog.json`)

One file per workspace lists the cases, their steps and what each step checks. The runner validates it before every run, and the page shows why when it is invalid. A complete example: `templates/catalog.example.json`.

## Top level

| key | required | meaning |
| --- | --- | --- |
| `title` | yes | Shown on the page. |
| `ticket`, `base`, `head` | no | Ticket ID and the commits under test. |
| `targets` | for UI runs; omit for headless-only suites | `{"phone": "<bundle ID>", "watch": "<bundle ID>"}`, `ipad`, `ios`, `mac`, or `{"<side>": {"platform": "ios\|ipados\|watchos\|macos", "bundleId": "<bundle ID>"}}`. |
| `cases` | yes | Case ID → case. IDs are letters, digits, `_ . -`, at most 64 characters. |
| `decisions` | no | Decision ID → `{"question": ..., "answer": ..., "source": ...}`. An answer needs a source. |
| `coverage` | no | `[{"change": "<diff path or symbol and its effect>", "cases": [IDs], "reason": "<why uncovered>"}]`. |

## Case

| key | meaning |
| --- | --- |
| `group`, `title`, `precondition`, `action`, `expected`, `source` | Required text. `source` names where the expectation comes from: a ticket, a spec section, a person's decision. |
| `basis` | `confirmed` (the source says so), `derived` (follows from the source; add `rationale`), `needs-decision` (link a `decision` without an answer), `observation`. |
| `method` | `simulator` (native UI driver), `headless` (pack hook without a UI driver), `manual`, `device` (needs real hardware), `sequence`. |
| `decision` | A decision ID. Required for `needs-decision`; its answer must exist for the other bases. |
| `steps` | Required for `simulator` cases with a `confirmed` or `derived` basis. |

Automated cases require a `confirmed` or `derived` basis. In a suite with headless cases, the default Run action selects only those cases. A headless failure never launches native UI as a fallback. The pack implements `headless.py CASE_ID RUN_DIR` (see `references/packs.md`); no particular browser, framework or bundle ID is required. With consent, select the native lane explicitly for app integration checks. Without eligible headless cases, the existing native catalog runs as before.

## Step

| key | meaning |
| --- | --- |
| `id`, `action`, `expected` | Required. `id` is unique in the case. |
| `setup` | `true` for a prerequisite. A setup step must verify itself with `checks`, `procedure` or `readiness`. |
| `clearCoverings` | Optional list of target sides, for setup only. Setup steps already resolve safe covers automatically; use this only to force declared app-pack coverings on a side. Add `keepCoverings: true` to a setup step that deliberately starts in a sheet or alert. |
| `commands` | UI actions, in order: `{"on": "phone", "action": "tap", "label": "Settings"}`. Actions: `tap`, `longPress`, `reveal`, `swipe`, `drag`, `type`, `crown`; fields as in `driver-protocol.md`. |
| `procedure` | Instead of `commands`: a named action in the pack's `step.py` that owns its UI steps and evidence. |
| `checks` | What must hold after the action, each within `within` seconds (default 10, at most 240). See below. |
| `readiness` | For setup steps that may already hold: reuse the scenario when it does, build it when it is missing. See below. |
| `capture` | Override the screenshot sides: `["phone", "watch"]`. By default a non-setup UI step captures the sides its commands/checks address (all selected sides for a procedure with no named side); a successful setup captures only explicitly requested sides. A mismatch attempts every selected side. Screenshots document what was displayed; they do not change an assertion verdict. |
| `review` | With `capture`: what a person should confirm in the screenshots. The case ends UNVERIFIED until they review it. |
| `teardown` | Optional cleanup steps, run after the case whatever its verdict (a pass, a failure, or a blocked step), and after a stop request: `{"id": "discard", "action": "Discard this run's recording", "expected": "No recording is active", "procedure": "discard-test-workout"}`. Each needs `id`, `action`, `expected` and a pack `procedure`; no `commands`, `checks`, `capture` or `review`. A teardown cannot change the case's verdict, but its failure is recorded so the next case is not blamed for the leftover scene. Write teardown procedures to be idempotent and to act only on resources this run created. |

Every step of an automated case needs `checks`, `review`, a `procedure` or `readiness`, and every case needs at least one non-setup step whose outcome is observable: `checks`, a `procedure`, or `review` with `capture`.

For secret input use `{"on":"phone","action":"type","textEnv":"COMPANION_INPUT_DEMO_TEST_PASSWORD"}`. `textEnv` names must begin with `COMPANION_INPUT_`; rename older references and their environment variables together. Supply the variable to `companion run` or `companion open` (restart an existing page server to pick up the value). An unset or empty variable blocks the step. Companion keeps these variables out of pack and agent subprocesses and sends the value to the driver over stdin. Use literal `text` only for non-secret input. Input can still be visible in screenshots, accessibility trees, or target and XCTest logs.

## Checks

- **One element:** `{"on": "phone", "exists": true, "label": "Sign In"}`, with exactly one of `label`, `identifier`, `contains`. `exists: true` requires it wholly on screen. `exists: false` requires it absent from the accessibility tree; an element scrolled out of view still counts as present.
- **A screen:** `{"on": "phone", "screen": "Settings", "layouts": [[{"role": "StaticText", "label": "Settings"}, {"role": "Button", "label": "Sign Out"}]]}`. The screen matches when all markers of any one layout are visible together in one window (each element's centre inside it). Markers use exact `role`, `label`, `identifier`, `title` (including macOS controls that have a title but no label), and `value`.
- **A pack probe:** `{"on": "phone", "probe": "auth-log", "mode": "after-action", "within": 30}`. `after-action` takes a cursor before the step's action and accepts only evidence after it; `current` reads the present state. Add `"visualFallback": "<what to look for>"` to fall back to a screenshot review when the probe cannot decide.

## Readiness

- **Probe:** `{"probe": "signed-in", "within": 15, "resolveConflict": "sign-out-previous-account"}`. The probe answers `ready` (the step is skipped), `missing` (the step's procedure or commands build it, then the probe must answer `ready`), `conflict` (a previous scenario is in the way; `resolveConflict` names the procedure that leaves it), or `pending`.
- **Screen:** `{"missingLayouts": [[...]]}` with exactly one `layouts` check. The ready screen skips the step; a recognised starting screen runs it; any other screen blocks.

- **Multiple starting pages:** use `readiness.routes` with one goal `layouts` check. Each route identifies one observed starting layout and one safe navigation control. The runner reads the foreground tree, reuses the goal if present, otherwise executes the one matching route, then reads again. This also handles a sheet over a known page. Before giving up, the runner looks for routes in the bound app pack and for a unique, visible platform tab named exactly like the goal or a useful starting page. It does not press similarly named ordinary content buttons. Conflicting routes, a loop or an ambiguous control block without guessing. Make source markers specific to the page or overlay, not just an `OK` button. Use a pack procedure for more complex setup such as seeding a disposable task and opening its resulting document. A case's prose `precondition` is not executable.

```json
{"setup":true,"id":"library","action":"Navigate to the library","expected":"The library is visible",
 "readiness":{"routes":[
   {"from":"Preview sheet","layouts":[[{"role":"Sheet","label":"Preview"},{"identifier":"close-preview"}]],"action":"click","control":{"identifier":"close-preview"}},
   {"from":"Project home","layouts":[[{"label":"Project home"},{"identifier":"open-library"}]],"action":"click","control":{"identifier":"open-library"}}]},
 "checks":[{"on":"mac","screen":"Library","within":15,"layouts":[[{"identifier":"library-list"}]]}]}
```

For reusable setup, put `navigation.json` in the **app pack**. Each target side has `routes` (as above, plus a `to` page name) and optional `pages` (page name → identifying layouts). Use stable screen names across features and actual tab titles for tab destinations. For a setup with a single named screen check, the runner works backwards from the screen and any local route origins, excludes unrelated edges, recognizes the current foreground layout, and executes one safe action at a time. An exact positive `exists` check can use the setup step ID as its pack destination. This requires no duplicate case-local commands. Existing procedures and probes retain ownership of their actions. Pure named screen setups can discover an exact tab even without a pack. Choose goal markers that identify content, not a permanently visible tab label.

The engine can dismiss an undeclared cover during setup when it identifies an overlay or presentation and recognizes a dismissal such as Close, Back, or Cancel. Acknowledgments such as OK and unknown controls (even the only button) are left alone, as are ordinary pages. Permission prompts are refused, and destructive prompts need a recognized dismissal. A learned choice is rechecked before being used. A pack `coverings` table remains available for app-specific controls the general resolver cannot identify. Add it alongside `pages` and `routes`; each covering uses the same `from`, `layouts`, `action`, and `control` fields as a case-local route (no `to`), or a `procedure`. Declared rules win over the generic resolver. The driver rechecks the observed control and covering scope before generic dismissal. A changed or unverified screen blocks setup instead of guessing. The runner re-reads the foreground after each dismissal and never repeats one in the same preflight. These rules never substitute for the setup's own checks.

`pages` identify the container, **not** test success. When the container is visible but the actual test prerequisite is not (for example a document is open but has no eligible data), the runner observes until the deadline and reports the missing markers instead of leaving the page or weakening the check. The app's fixture or preparation procedure owns creating eligible data. On first integration, verify the installed build against the intended build product and prove the route from a non-goal screen. Permission dialogs and destructive choices are never automatic routes; an ambiguity in the cover itself also stops with evidence.

## Scene construction

A run must not depend on the screen the previous person or case left behind. Three rules make that hold without editing each case:

1. **Each case leaves its own scene.** Declare `teardown` for every case that starts a recording, opens a document, enables an edit mode or creates disposable data. The runner executes it after the case's verdict, and once more when a stop request ends the run, so a blocked case cannot poison the next one.
2. **App-side conflicts are repaired, not reported.** A setup step or opening step that observes the wrong app state goes to scene repair, which constructs the declared starting state and re-verifies it. A pack must not label leftover app state as an external prerequisite.
3. **Only real external prerequisites skip repair.** `packkit.ExternalPrerequisite(reason, scope=...)` exits with the scope marker and is accepted only for `hardware` (fold controls, posture, a missing device), `credentials` (login or test account), `permissions` (system permission), `host` (tooling outside the app) and `fixture` (disposable data the case must not create destructively). An exit code 5 without a recognized scope marker is treated as an app-side conflict and repaired.

- **Opt-in scenario builder fallback:** Enable **Allow agent repair for next run** on the page or use `companion run --agent-repair`. When deterministic setup or a case's opening step ends `BLOCKED` and `chat.command` is configured, the agent can inspect live evidence and drive the attached test targets before the runner re-verifies once. Repair is off by default, independent of side chat. Pure assertion failures (`FAIL` / `Mismatch`) never trigger the scenario builder. Prefer language-independent `identifier` markers over localized `label` text so catalogs work across simulator UI languages.

## Verdicts

- **PASS:** every declared check matched.
- **FAIL:** a check observed the wrong outcome.
- **BLOCKED:** a prerequisite or action could not be completed, so the outcome is unknown.
- **UNVERIFIED:** the remaining question needs a person to review the evidence.
- **NOT_RUN:** the run stopped before the case (including when stopped cleanly via **Stop run** / `POST /api/stop`).
