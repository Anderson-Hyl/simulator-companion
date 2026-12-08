# Companion page guide

The page is local to one workspace. The top bar names the suite and ticket and holds run controls. The left column is the case library, the center shows a Run Summary or a case and its evidence, and the right column is Side chat and the Outbox.

## Case library and detail

Search by case ID or words in its title, group, or action. Grouped rows show the latest available result or review; opening a row shows that case's latest attempt when there is one. Use the attempt chips to inspect older evidence, or **Current case guide** to read the current catalog. Earlier attempts are labeled. Historical definitions come from the run's `catalog.snapshot.json` and recorded timeline, not later edits; older runs with no snapshot are labeled rather than filled in with current expectations.

Case detail shows the verdict and reason, any recorded duration, review controls, starting conditions, links, and all steps. Select a numbered step to read its action, expected result, and recorded verdict detail or observations. Observation rows show time and phase (for example setup, action, check, or Agent repair). Follow evidence links to logs, trees and proofs when recorded. Device screenshots show what was captured for that step; a missing image is not a verdict. **Left/Right** moves between steps when focus is outside a text field.

## Run Summary and reviews

The Run Summary identifies the run, outcome, scope, state, duration, and any recorded targets and commit. **Verification conclusions** explain what the run established. **Needs attention** shows failures, blockers and unverified cases; it can group cases with a shared cause. **Verified** shows cases that passed. Cards can include the decisive step, duration, action, expected/observed behavior, findings, review status, screenshots and evidence links. **Inspect first issue** or a card's **Inspect** button opens the relevant evidence. Earlier run summaries are labeled and are selectable from the recent run chips.

**Coverage boundaries** separate unfinished cases in this attempt, automated cases not selected, cases excluded by the run mode, and manual or separate checks. A code coverage map, when present, maps changes to cases; it is not proof that the whole feature was tested.

- **Passed (PASS):** the declared checks matched. **Failed (FAIL):** a check observed a mismatch.
- **Blocked (BLOCKED):** a prerequisite or action did not complete; the target outcome is unknown.
- **Needs review (UNVERIFIED):** the automated evidence was inconclusive. A person can record **Matches expectation** or **Does not match** after inspecting it.
- **Not run (NOT_RUN):** the case did not complete with a verdict in this attempt, for example because the run stopped early.

Human review is separate from the machine verdict. **Mark as reviewed** acknowledges a finished result; manual cases can be marked done from their guide when the case is ready for review. **Reopen review** clears a decision. Review does not turn a machine failure into a pass or an unverified case into an automated check.

## Run controls

- **Run all** starts a new attempt for the automated cases eligible in the current runner mode. It does not run manual cases or cases excluded by mode. In a mixed catalog, the default favors headless coverage; native smoke cases are separate. **Run this case** and **Run again (current catalog)** use today's runnable case definition, not the older snapshot you might be viewing.
- **Follow the current run** returns to live progress. **Stop run** asks the active runner to cancel its current action, finish teardown, mark remaining cases as not run, and save the partial report and evidence. Wait for teardown to finish before leaving or running again. A stop cannot undo input or a simulator boot already sent. Stop does not shut down previously attached simulator drivers; a new attachment that is still in progress is cancelled before the runner releases its target locks. This is separate from **Stop** in the chat.
- **Allow agent repair for next run** is off by default. If you enable it and confirm, the configured agent can inspect evidence and drive live targets to rebuild a blocked setup before re-verification, independently of the side chat mode. **Skip agent repair** cancels the repair or discards its result if it is still being finalized. It does not undo input the agent already sent. If the runner has already accepted the result, the request is rejected.

## Side chat and Outbox

**Ask** is read-only: it answers page questions from this guide and uses the main session brief, run evidence, and relevant project code. It cannot change files or drive targets. **Operate** is an explicit mode that can drive live targets and edit companion scripts; the page shows a warning. Switching requires confirmation and waits until the run and chat answer are idle. If Ask is unavailable, see the `chat.readOnlyCommand` configuration hint. **Stop** in chat cancels the answer. **Insert current step** adds a reference; clicking a reference in a message opens that evidence. **Ctrl/Cmd+Enter** sends the message.

**Context used** shows the mode and agent, brief and modification time, listed changed files, references, guide hash, outbox count, and sections assembled for an answer. Ask proposals are not edits: open the full file preview, then Apply or Reject each change. Only the feature pack (`pack/`) and workspace `catalog.json` can be proposed; catalog edits require extra confirmation. Apply needs an idle workspace and a bound main session, refuses stale content, saves a backup and records a companion change in the Outbox.

**Send to main session** puts an answer in the bound session's Outbox. The Outbox shows where items go and the main session's recorded decisions. Items are delivered on the next hooked prompt or through `companion outbox pull`, not by waking the main session.

## Reports

**Original run report** opens the recorded report. **Copy reviewed report** copies Markdown; **Export reviewed report** downloads a separate Markdown report with the run ID, export time and current human decisions alongside the machine verdicts. Neither changes the original. The page has no import control.
