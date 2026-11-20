# Catalog (`catalog.json`)

One file per workspace lists the cases, their steps and what each step checks. The runner validates it before every run, and the page shows why when it is invalid. A complete example: `templates/catalog.example.json`.

## Top level

| key | required | meaning |
| --- | --- | --- |
| `title` | yes | Shown on the page. |
| `ticket`, `base`, `head` | no | Ticket ID and the commits under test. |
| `targets` | yes | `{"phone": "<bundle ID>", "watch": "<bundle ID>"}`; one or both sides. |
| `cases` | yes | Case ID → case. IDs are letters, digits, `_ . -`, at most 64 characters. |
| `decisions` | no | Decision ID → `{"question": ..., "answer": ..., "source": ...}`. An answer needs a source. |
| `coverage` | no | `[{"change": "<diff path or symbol and its effect>", "cases": [IDs], "reason": "<why uncovered>"}]`. |

## Case

| key | meaning |
| --- | --- |
| `group`, `title`, `precondition`, `action`, `expected`, `source` | Required text. `source` names where the expectation comes from: a ticket, a spec section, a person's decision. |
| `basis` | `confirmed` (the source says so), `derived` (follows from the source; add `rationale`), `needs-decision` (link a `decision` without an answer), `observation`. |
| `method` | `simulator` (automated), `manual`, `device` (needs real hardware), `sequence`. |
| `decision` | A decision ID. Required for `needs-decision`; its answer must exist for the other bases. |
| `steps` | Required for `simulator` cases with a `confirmed` or `derived` basis. |

Only `simulator` cases with a `confirmed` or `derived` basis and steps run automatically. The rest show on the page for a person to work through and mark done.

## Step

| key | meaning |
| --- | --- |
| `id`, `action`, `expected` | Required. `id` is unique in the case. |
| `setup` | `true` for a prerequisite. A setup step must verify itself with `checks`, `procedure` or `readiness`. |
| `commands` | UI actions, in order: `{"on": "phone", "action": "tap", "label": "Settings"}`. Actions: `tap`, `longPress`, `reveal`, `swipe`, `drag`, `type`, `crown`; fields as in `driver-protocol.md`. |
| `procedure` | Instead of `commands`: a named action in the pack's `step.py` that owns its UI steps and evidence. |
| `checks` | What must hold after the action, each within `within` seconds (default 10, at most 240). See below. |
| `readiness` | For setup steps that may already hold: reuse the scenario when it does, build it when it is missing. See below. |
| `capture` | Sides to screenshot after the step: `["phone", "watch"]`. A failed step captures every side anyway. |
| `review` | With `capture`: what a person should confirm in the screenshots. The case ends UNVERIFIED until they review it. |

Every step of an automated case needs `checks`, `review`, a `procedure` or `readiness`, and every case needs at least one non-setup step whose outcome is observable: `checks`, a `procedure`, or `review` with `capture`.

## Checks

- **One element:** `{"on": "phone", "exists": true, "label": "Sign In"}`, with exactly one of `label`, `identifier`, `contains`. `exists: true` requires it wholly on screen. `exists: false` requires it absent from the accessibility tree; an element scrolled out of view still counts as present.
- **A screen:** `{"on": "watch", "screen": "Workout map", "layouts": [[{"role": "Button", "label": "map_layers_outline"}, {"label": "heart_fill"}]]}`. The screen matches when all markers of any one layout are visible together in one window (each element's centre inside it). Markers use exact `role`, `label`, `identifier`, `value`.
- **A pack probe:** `{"on": "phone", "probe": "receipt", "mode": "after-action", "within": 30}`. `after-action` takes a cursor before the step's action and accepts only evidence after it; `current` reads the present state. Add `"visualFallback": "<what to look for>"` to fall back to a screenshot review when the probe cannot decide.

## Readiness

- **Probe:** `{"probe": "watch-running", "within": 15, "resolveConflict": "end-old-scenario"}`. The probe answers `ready` (the step is skipped), `missing` (the step's procedure or commands build it, then the probe must answer `ready`), `conflict` (a previous scenario is in the way; `resolveConflict` names the procedure that leaves it), or `pending`.
- **Screen:** `{"missingLayouts": [[...]]}` with exactly one `layouts` check. The ready screen skips the step; a recognised starting screen runs it; any other screen blocks.

## Verdicts

- **PASS:** every declared check matched.
- **FAIL:** a check observed the wrong outcome.
- **BLOCKED:** a prerequisite or action could not be completed, so the outcome is unknown.
- **UNVERIFIED:** the remaining question needs a person to review the evidence.
- **NOT_RUN:** the run stopped before the case.
