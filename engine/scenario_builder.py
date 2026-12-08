"""Intelligent scenario discovery and setup builder invoked when deterministic setup blocks."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess

import paths
import sandbox
from screen_evidence import summarize_tree

DEFAULT_TIMEOUT = 180
JSON_BLOCK = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)


def is_available(workspace, env=None):
    """Repair requires explicit opt-in, independent of the side chat mode."""
    environ = os.environ if env is None else env
    consent = environ.get("COMPANION_AUTO_PREPARE")
    if not (consent == "1" if consent is not None else workspace.config.get("autoPrepare") is True):
        return False
    cmd = workspace.chat.get("command")
    if not isinstance(cmd, list) or not cmd or not all(isinstance(part, str) and part for part in cmd):
        return False
    return bool(shutil.which(cmd[0]) or Path(cmd[0]).is_file())


def prepare_timeout(workspace, env=None):
    """Timeout in seconds for one scenario-builder invocation."""
    environ = os.environ if env is None else env
    raw = environ.get("COMPANION_PREPARE_TIMEOUT")
    if not raw:
        raw = (workspace.config.get("scenarioBuilder") or {}).get("timeout")
    try:
        value = float(raw) if raw not in (None, "") else float(DEFAULT_TIMEOUT)
    except (TypeError, ValueError):
        value = float(DEFAULT_TIMEOUT)
    return max(10.0, min(600.0, value))


def _format_command(template, prompt, output_path):
    parts = [str(part) for part in template]
    command = [
        prompt if part == "{prompt}" else str(output_path) if part == "{output}" else part
        for part in parts
    ]
    if "{prompt}" not in parts:
        command.append(prompt)
    return command


def build_context(workspace, plan, case_id, step, mismatch, env, selected_devices,
                  pre_trees, pre_shots, result_path):
    """Build the self-contained markdown instructions for the scenario builder agent."""
    case = plan["cases"][case_id]
    is_setup = bool(step.get("setup"))
    if is_setup:
        boundary = (
            "This is a **setup** step (`setup: true`). Your job is to bring the app to the state where this step's "
            "checks and expected outcome hold, then stop so the runner can re-verify them."
        )
    else:
        boundary = (
            "This is a **non-setup** step (`setup: false`, first step of the case). Your job is ONLY to construct the "
            "case's prerequisite / starting state so that when the runner re-executes this step from the start, its "
            "starting screen and expected controls are ready. **Do NOT perform the step's business test action yourself.**"
        )

    evidence_sections = []
    for side in selected_devices:
        tree_path = pre_trees.get(side)
        shot_path = pre_shots.get(side)
        digest = summarize_tree(tree_path.read_text(encoding="utf-8", errors="replace")) if tree_path and tree_path.is_file() else "Tree unavailable."
        evidence_sections.append(
            f"### Side: `{side}`\n"
            f"- Tree file: `{tree_path}`\n"
            f"- Screenshot: `{shot_path}`\n"
            f"```\n{digest}\n```"
        )

    repos_text = ", ".join(str(p) for p in workspace.repositories) or "none configured"
    pack_text = ", ".join(str(p) for p in workspace.pack_layers) or "none"
    brief_text = str(workspace.brief)
    targets_json = env.get("COMPANION_TARGETS_JSON", "{}")

    return f"""# Scenario Builder Context

## Case Under Test
- **Suite:** {plan.get('title', '')}
- **Case ID:** `{case_id}`
- **Title:** {case.get('title', '')}
- **Precondition:** {case.get('precondition', '')}
- **Case action:** {case.get('action', '')}
- **Case expected:** {case.get('expected', '')}

## Blocked Step
- **Step ID:** `{step.get('id', '')}`
- **Setup step:** `{str(is_setup).lower()}`
- **Step action:** {step.get('action', '')}
- **Step expected:** {step.get('expected', '')}
- **Procedure:** `{step.get('procedure', 'none')}`
- **Checks JSON:**
```json
{json.dumps(step.get("checks", []), ensure_ascii=False, indent=2)}
```
- **Runner failure reason:** {mismatch}

## Role Boundary
{boundary}

## Live Target Drivers (Already Attached & Locked)
The UI drivers are **already attached and locked** by this test run.
- **Targets:** `{targets_json}`
- Drive UI directly with:
  - `"{paths.ENGINE}/drive.sh" <side> '<json>'` (actions: `activate`, `tap`, `click`, `doubleTap`, `longPress`, `reveal`, `swipe`, `scroll`, `drag`, `type`, `key`, `exists`, `tree`)
  - `"{paths.ENGINE}/shot.sh" <side> "<output.png>"`
- **NEVER** run `simulators.sh`, `ready-drivers.sh`, `restart-drivers.sh`, `xcodebuild`, `simctl boot`, `simctl shutdown`, or `simctl uninstall`.

## Current Foreground Evidence
{chr(10).join(evidence_sections) if evidence_sections else "No target evidence captured."}

## Read-Only Project & Workspace References
- **Brief:** `{brief_text}` (read if account details, test fixtures, or environment notes are needed)
- **Pack:** `{pack_text}` (read-only reference)
- **Repositories (READ-ONLY):** `{repos_text}` (you may read source/localization/auth/navigation code to understand routes and labels)

## Universal Rules
1. **Observe -> Act -> Observe:** Read the current tree (and take a screenshot if controls lack accessibility labels), take one deliberate UI action via `drive.sh`, then read the new tree to confirm progress before taking the next action.
2. **Any Locale & Identifier Awareness:** Target simulators may be running in any UI language (Chinese, Japanese, English, etc.). Read the actual live accessibility labels/identifiers and inspect app localization strings read-only when navigating.
3. **Verify Before Dismissing an Overlay:** Use the foreground evidence and pack rules to identify the specific covering screen and its safe dismissal. Do not treat a generic Close, OK, or Confirm button as permission to dismiss an unrecognized alert or sheet. Read the screen again before continuing.
4. **Authorized Scenario Transitions:** State transitions explicitly required by the case's precondition or setup step (such as signing out to reach a logged-out welcome screen, switching tabs/menus/settings, or closing sheets/documents) are authorized on test targets.
5. **Never Modify Repositories or Catalog:** Do NOT edit any files in `{repos_text}`, `{paths.ENGINE}`, or `catalog.json`.
6. **Hard Stops (report `status: "blocked"`):**
   - Required login/test credentials are missing from the brief, pack, or fixtures.
   - Reaching the state requires deleting real user data, making real purchases/network side effects, or changing simulator hardware/fold posture that cannot be driven via UI.
   - You reached the exact right visual screen, **but** hardcoded catalog check labels cannot match because the simulator is running in a different locale (explain the exact locale/label mismatch in `summary`).

## Required Output Contract
When finished, write a JSON file to `{result_path}` with this exact schema:
```json
{{
  "status": "ready",
  "summary": "Brief factual description of what state the app is now in (or why it is blocked).",
  "actions": ["Short description of each UI action taken"]
}}
```
Allowed `status` values: `"ready"` or `"blocked"`.
"""


def _parse_result(result_path, fallback_text):
    """Parse the scenario builder's JSON result file or fallback stdout."""
    data = None
    if result_path.is_file():
        try:
            data = json.loads(result_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = None
    if not isinstance(data, dict) and fallback_text:
        for match in JSON_BLOCK.finditer(fallback_text):
            try:
                candidate = json.loads(match.group(1))
                if isinstance(candidate, dict) and candidate.get("status") in ("ready", "blocked"):
                    data = candidate
            except ValueError:
                continue
        if data is None:
            for line in reversed(fallback_text.splitlines()):
                line = line.strip()
                if line.startswith("{") and line.endswith("}"):
                    try:
                        candidate = json.loads(line)
                        if isinstance(candidate, dict) and candidate.get("status") in ("ready", "blocked"):
                            data = candidate
                            break
                    except ValueError:
                        continue
    if not isinstance(data, dict) or data.get("status") not in ("ready", "blocked"):
        return {
            "status": "blocked",
            "summary": "Scenario builder did not return a valid ready/blocked result.",
            "actions": [],
        }
    summary = data.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        summary = "Scenario prepared." if data["status"] == "ready" else "Scenario could not be prepared."
    raw_actions = data.get("actions")
    actions = [str(a).strip() for a in raw_actions if str(a).strip()] if isinstance(raw_actions, list) else []
    return {
        "status": data["status"],
        "summary": summary.strip(),
        "actions": actions,
    }


def prepare_scenario(workspace, plan, case_id, step, mismatch, directory, env,
                     selected_devices, pre_trees, pre_shots, *, run_child, observed=None):
    """Invoke the configured agent CLI to inspect the live screen and construct the scenario."""
    step_id = step["id"]
    prefix = f"{case_id}+{step_id}"
    context_path = directory / f"{prefix}+prepare-context.md"
    result_path = directory / f"{prefix}+prepare-result.json"
    answer_path = directory / f"{prefix}+prepare-answer.txt"
    log_path = directory / f"{prefix}+prepare.log"
    result_path.unlink(missing_ok=True)
    answer_path.unlink(missing_ok=True)

    context_text = build_context(
        workspace, plan, case_id, step, mismatch, env,
        selected_devices, pre_trees, pre_shots, result_path,
    )
    context_path.write_text(context_text, encoding="utf-8")

    prompt = (
        f"You are preparing the test scenario for a simulator companion run. "
        f"First read {context_path}, follow its instructions using the already-attached UI drivers, "
        f"and write the JSON result file it specifies."
    )
    command = _format_command(workspace.chat["command"], prompt, answer_path)
    prepare_env = dict(
        paths.child_environment(env),
        PYTHONUNBUFFERED="1",
        COMPANION_WORKSPACE=str(workspace.directory),
        COMPANION_ENGINE=str(paths.ENGINE),
        COMPANION_PREPARE_RESULT=str(result_path),
        COMPANION_TRACE_DRIVE="1",
        COMPANION_TRACE_CASE=case_id,
        COMPANION_TRACE_STEP=step_id,
    )
    timeout = prepare_timeout(workspace, env)
    repo_snapshots = {}
    outcome = None
    streamed = 0
    last_streamed = None
    try:
        command = sandbox.protect_repository_writes(command, workspace.repositories)
        repo_snapshots = {repo: sandbox.snapshot_repository(repo) for repo in workspace.repositories}
        with log_path.open("w", encoding="utf-8") as log_file:
            def _on_line(line):
                nonlocal streamed, last_streamed
                log_file.write(line + "\n")
                log_file.flush()
                if not observed or streamed >= 30:
                    return
                clean = line.strip()
                if not clean or clean.startswith("```") or clean in ("---", "***") or clean[0] in "{[}]":
                    return
                if len(clean) > 180:
                    clean = clean[:177] + "…"
                if clean == last_streamed:
                    return
                last_streamed = clean
                streamed += 1
                observed(clean)

            completed = run_child(
                command,
                env=prepare_env,
                cwd=workspace.directory,
                timeout=timeout,
                capture=True,
                merge_stderr=True,
                on_line=_on_line,
            )
        answer_text = answer_path.read_text(encoding="utf-8", errors="replace") if answer_path.is_file() else ""
        fallback = "\n".join(part for part in (answer_text, completed.stdout or "") if part)
        outcome = _parse_result(result_path, fallback)
        if completed.returncode != 0 and outcome["status"] != "ready":
            outcome["summary"] = f"{outcome['summary']} (agent exit {completed.returncode})"
    except subprocess.TimeoutExpired as error:
        if error.stdout:
            text = error.stdout.decode("utf-8", errors="replace") if isinstance(error.stdout, bytes) else error.stdout
            with log_path.open("a", encoding="utf-8") as log_file:
                log_file.write(text)
        outcome = {
            "status": "blocked",
            "summary": f"Scenario builder timed out after {int(timeout)}s.",
            "actions": [],
        }
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        with log_path.open("a", encoding="utf-8") as log_file:
            log_file.write(f"Failed to launch scenario builder: {error}\n")
        outcome = {
            "status": "blocked",
            "summary": f"Could not run scenario builder: {error}",
            "actions": [],
        }
    finally:
        for repo, before in repo_snapshots.items():
            try:
                files, metadata_changed = sandbox.repository_changes(before, sandbox.snapshot_repository(repo))
            except (OSError, subprocess.SubprocessError):
                note = f"Could not check {repo} for concurrent changes."
            else:
                if not files and not metadata_changed:
                    continue
                note = f"Repository {repo} changed during repair; left untouched."
            with log_path.open("a", encoding="utf-8") as log_file:
                log_file.write("\n" + note + "\n")
            if observed:
                observed(note)

    outcome["log_file"] = log_path.name
    return outcome
