"""Single source of truth for run verification summaries and Markdown reports.

Both the Companion Viewer's Run Summary view and `report.md` consume the exact
same structured summary produced from `events.jsonl` (without mutating historical
events or verdicts).
"""
from datetime import datetime
import json
from pathlib import Path

CATALOG_SNAPSHOT = "catalog.snapshot.json"
NO_SNAPSHOT = "No catalog snapshot for this run. Only recorded events are shown; catalog coverage cannot be reconstructed."
TERMINAL_STATES = {"Completed", "Interrupted", "Stopped", "Could not start"}
PASS_BOILERPLATE = {
    "All declared checks matched.",
    "Pack runner exited with 0. See runner.log.",
}
REVIEW_LABELS = {
    "reviewed": "Reviewed",
    "passed": "Matches expectation",
    "failed": "Does not match",
}
STATUS_LABELS = {
    "PASS": "Passed",
    "FAIL": "Failed",
    "BLOCKED": "Blocked",
    "UNVERIFIED": "Needs review",
    "NOT_RUN": "Not run",
    "RUNNING": "Running",
    "QUEUED": "Queued",
}
ISSUE_ACTION_HINTS = {
    "BLOCKED": "Prerequisite or action failed; target behavior was not verified. Resolve the blocker and rerun.",
    "FAIL": "Observed behavior differed from expectation. Inspect the step evidence and screenshot.",
    "UNVERIFIED": "Automated evidence did not settle the outcome. Review the captured screenshot and logs.",
}
ATTENTION_STATUSES = {"FAIL", "BLOCKED", "UNVERIFIED"}
EVIDENCE_SUFFIXES = {".txt", ".log", ".json"}

_NOISY_CHECK_PREFIXES = (
    "Checking: ",
    "Marking pre-action cursor ",
)
_NOISY_SETUP_PREFIXES = (
    "Checking readiness probe ",
    "Checking screen ",
)


def load_events(directory):
    """Read complete JSONL lines from `<directory>/events.jsonl`."""
    path = Path(directory) / "events.jsonl"
    if not path.is_file() or path.is_symlink():
        return []
    events = []
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            if line.endswith("\n") and line.strip():
                events.append(json.loads(line))
    return events


def parse_timestamp(value):
    if not value or not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def duration_seconds(start_iso, end_iso):
    start = parse_timestamp(start_iso)
    end = parse_timestamp(end_iso)
    if start is None or end is None:
        return None
    return max(0, int(round((end - start).total_seconds())))


def format_duration(seconds):
    if seconds is None:
        return ""
    total = max(0, int(seconds))
    minutes, rem = divmod(total, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{rem:02d}"
    return f"{minutes:02d}:{rem:02d}"


def _clean_cell(text):
    return " ".join(str(text or "").replace("|", " / ").splitlines()).strip()


def _normalize_reason(text):
    return " ".join(str(text or "").split()).strip()


def is_automated_case(case_def):
    if not isinstance(case_def, dict) or case_def.get("basis") not in {"confirmed", "derived"}:
        return False
    method = case_def.get("method")
    return method == "headless" or (method == "simulator" and bool(case_def.get("steps")))


def _is_key_observation(event):
    phase = event.get("phase") or ""
    detail = (event.get("detail") or "").strip()
    if not detail and not event.get("file") and not isinstance(event.get("finding"), dict):
        return False
    if detail.startswith("… additional output omitted"):
        return False
    if phase in ("driver", "action"):
        return False
    if phase == "check" and detail.startswith(_NOISY_CHECK_PREFIXES):
        return False
    if phase == "setup" and detail.startswith(_NOISY_SETUP_PREFIXES):
        return False
    if phase == "prepare" and detail.startswith(("Prerequisite not ready (", "Scenario builder reported ready.")):
        return False
    return True


def extract_case_findings(events, case_id):
    """Return structured findings emitted for one case, preserving emission order."""
    items = []
    seen = set()
    for event in events:
        if event.get("kind") != "observed" or event.get("case") != case_id:
            continue
        raw = event.get("finding")
        if event.get("phase") != "finding" and not isinstance(raw, dict):
            continue
        payload = raw if isinstance(raw, dict) else {}
        status = str(payload.get("status") or "info").lower()
        behavior = str(payload.get("behavior") or "").strip()
        expected = str(payload.get("expected") or "").strip()
        observed = str(payload.get("observed") or event.get("detail") or "").strip()
        evidence = str(payload.get("evidence") or event.get("file") or "").strip()
        step = event.get("step") or ""
        if not observed and not behavior:
            continue
        key = (step, status, behavior, expected, observed, evidence)
        if key in seen:
            continue
        seen.add(key)
        items.append({
            "step": step,
            "status": status,
            "behavior": behavior,
            "expected": expected,
            "observed": observed,
            "evidence": evidence,
        })
    return items


def extract_case_observations(events, case_id, *, setup_steps=None):
    """Return high-signal verification observations for one case, filtering driver transport noise."""
    setup_ids = set(setup_steps or ())
    seen = set()
    items = []
    for event in events:
        if event.get("kind") != "observed" or event.get("case") != case_id:
            continue
        if not _is_key_observation(event):
            continue
        step = event.get("step") or ""
        phase = event.get("phase") or ""
        detail = (event.get("detail") or "").strip()
        filename = event.get("file") or ""
        dedup_key = (step, detail, filename)
        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        entry = {
            "step": step,
            "phase": phase,
            "detail": detail,
            "file": filename,
            "setup": step in setup_ids,
            "time": event.get("time") or "",
        }
        if isinstance(event.get("finding"), dict):
            entry["finding"] = event["finding"]
        items.append(entry)
    return items


def _join_highlights(details, limit=2, max_chars=240):
    chosen = []
    seen = set()
    for text in details:
        clean = " ".join(str(text or "").split())
        if not clean or clean in seen:
            continue
        seen.add(clean)
        chosen.append(clean)
        if len(chosen) >= limit:
            break
    joined = " · ".join(chosen)
    if len(joined) > max_chars:
        return joined[:max_chars - 1].rstrip(" ·") + "…"
    return joined


def _finding_summary_text(finding):
    behavior = finding.get("behavior") or ""
    observed = finding.get("observed") or ""
    if behavior and observed and not observed.startswith(behavior):
        return f"{behavior}: {observed}"
    return observed or behavior


def pass_summary_detail(events, case_id, *, setup_steps=None, step_id=None):
    """Build a concise human-readable PASS conclusion from actual recorded observations."""
    setup_ids = set(setup_steps or ())
    findings = extract_case_findings(events, case_id)
    if findings:
        non_setup_f = [f for f in findings if f["step"] not in setup_ids]
        f_pool = non_setup_f or findings
        if step_id:
            step_f = [f for f in f_pool if f["step"] == step_id]
            if step_f:
                f_pool = step_f
        pass_f = [f for f in f_pool if f["status"] in ("pass", "info")] or f_pool
        texts = [_finding_summary_text(f) for f in pass_f if _finding_summary_text(f)]
        if texts:
            return _join_highlights(texts[-2:])

    obs = extract_case_observations(events, case_id, setup_steps=setup_steps)
    if not obs:
        return ""
    # Prioritize verification output & check outcomes on the deciding or non-setup steps.
    non_setup = [item for item in obs if not item["setup"] and item["phase"] != "cleanup"]
    pool = non_setup or obs
    if step_id:
        step_items = [item for item in pool if item["step"] == step_id]
        if step_items:
            pool = step_items
    elif non_setup:
        last_step = non_setup[-1]["step"]
        last_step_items = [item for item in non_setup if item["step"] == last_step]
        if last_step_items:
            pool = last_step_items

    check_and_output = [
        item["detail"] for item in pool
        if item["phase"] in ("finding", "output", "check") and item["detail"]
    ]
    if check_and_output:
        if len(check_and_output) > 2:
            check_and_output = check_and_output[-2:]
        return _join_highlights(check_and_output)

    fallback = [
        item["detail"] for item in pool
        if item["detail"] and not item["file"]
    ]
    if fallback:
        return _join_highlights(fallback[-2:])
    return ""


def _evidence_label(filename):
    if filename.endswith(".before-prepare.tree.txt"):
        parts = filename[:-len(".before-prepare.tree.txt")].split("+")
        side = parts[-1] if len(parts) >= 3 else "screen"
        return f"{side} tree (before prepare)"
    if filename.endswith(".tree.txt"):
        parts = filename[:-len(".tree.txt")].split("+")
        side = parts[-1] if len(parts) >= 3 else "screen"
        return f"{side} accessibility tree"
    if filename.endswith("+prepare.log"):
        return "scenario builder log"
    return filename


def _case_evidence_files(case_id, case_events, directory):
    files = []
    seen = set()
    for event in case_events:
        if event.get("kind") == "observed" and event.get("file"):
            name = event["file"]
            if name not in seen:
                seen.add(name)
                files.append({
                    "step": event.get("step") or "",
                    "file": name,
                    "label": _evidence_label(name),
                })
    if directory:
        root = Path(directory)
        if root.is_dir():
            prefixes = (f"{case_id}+", f"{case_id}-")
            for child in sorted(root.iterdir(), key=lambda p: p.name):
                if child.is_symlink() or not child.is_file():
                    continue
                if child.suffix not in EVIDENCE_SUFFIXES:
                    continue
                if not child.name.startswith(prefixes):
                    continue
                if child.name in seen:
                    continue
                seen.add(child.name)
                parts = child.name.split("+")
                step = parts[1] if len(parts) >= 3 else ""
                files.append({
                    "step": step,
                    "file": child.name,
                    "label": _evidence_label(child.name),
                })
    return files


def _headline_and_outcome(counts, total, state, terminal, *, scope="all", unrun_count=0):
    if total == 0:
        if state == "Could not start":
            return "BLOCKED", "The run could not start."
        return ("RUNNING" if not terminal else "NOT_RUN"), ("Preparing the run." if not terminal else "No cases recorded in this run.")

    finished = sum(counts[k] for k in ("PASS", "FAIL", "BLOCKED", "UNVERIFIED", "NOT_RUN"))
    parts = []
    for key, label in (
        ("PASS", "passed"),
        ("FAIL", "failed"),
        ("BLOCKED", "blocked"),
        ("UNVERIFIED", "needs review"),
        ("NOT_RUN", "not run"),
    ):
        if counts[key]:
            parts.append(f"{counts[key]} {label}")

    if not terminal:
        detail = f" ({', '.join(parts)})" if parts else ""
        return "RUNNING", f"Run in progress · {finished} of {total} finished{detail}"

    if counts["FAIL"]:
        outcome = "FAIL"
    elif counts["BLOCKED"]:
        outcome = "BLOCKED"
    elif counts["UNVERIFIED"]:
        outcome = "UNVERIFIED"
    elif counts["NOT_RUN"]:
        outcome = "NOT_RUN"
    else:
        outcome = "PASS"

    if outcome == "PASS" and counts["PASS"] == total:
        if scope != "all" and unrun_count:
            noun = "selected case" if total == 1 else "selected cases"
            return "PASS", f"{total} {noun} passed (partial run: {unrun_count} automated not run)"
        return "PASS", f"All {total} case{'s' if total != 1 else ''} passed"

    summary_line = ", ".join(parts) if parts else state
    if scope != "all" and unrun_count:
        return outcome, f"{summary_line} (partial run: {unrun_count} automated not run)"
    return outcome, summary_line


def _resolve_targets_context(events, suite):
    context_event = next((e for e in reversed(events) if e.get("kind") == "context"), None)
    raw = (context_event or {}).get("targets")
    if isinstance(raw, dict) and raw:
        return raw
    fallback = {}
    for side, entry in (suite.get("targets") or {}).items():
        if isinstance(entry, str):
            fallback[side] = {"platform": side, "bundle": entry}
        elif isinstance(entry, dict):
            fallback[side] = {
                "platform": entry.get("platform") or side,
                "bundle": entry.get("bundleId") or "",
            }
    return fallback


def _group_issues(cases):
    groups = []
    index = {}
    for item in cases:
        status = item["status"]
        if status not in ATTENTION_STATUSES:
            continue
        reason = _normalize_reason(item.get("verdictDetail") or item.get("conclusion"))
        key = (status, reason)
        if key not in index:
            entry = {
                "status": status,
                "reason": reason,
                "actionHint": ISSUE_ACTION_HINTS[status],
                "cases": [],
                "count": 0,
            }
            index[key] = entry
            groups.append(entry)
        group = index[key]
        group["cases"].append(item["case"])
        group["count"] = len(group["cases"])
    return groups


def _case_ref_list(items, limit=6):
    if len(items) <= limit:
        return ", ".join(
            f"{item['case']} ({item['title']})"
            if item.get("title") and item["title"] != item["case"]
            else item["case"]
            for item in items
        )
    return ", ".join(item["case"] for item in items[:limit]) + "…"


def _build_takeaway(cases, counts, issue_groups, unrun_automated, manual_cases, scope, terminal):
    case_by_id = {c["case"]: c for c in cases}
    lines = []
    passed = [c for c in cases if c["status"] == "PASS"]
    if passed:
        ids = _case_ref_list(passed)
        if counts["PASS"] == len(cases) and scope == "all" and terminal:
            lines.append(f"Verified: All {counts['PASS']} automated case{'s' if counts['PASS'] != 1 else ''} passed ({ids}).")
        else:
            lines.append(f"Verified: {counts['PASS']} case{'s' if counts['PASS'] != 1 else ''} passed ({ids}).")

    for group in issue_groups[:3]:
        group_items = [case_by_id.get(cid, {"case": cid}) for cid in group["cases"]]
        ids = _case_ref_list(group_items)
        if group["status"] == "FAIL":
            lines.append(f"Differs from expectation ({ids}): {group['reason']}")
        elif group["status"] == "BLOCKED":
            lines.append(f"Blocked / needs intervention ({ids}): {group['reason']}")
        else:
            lines.append(f"Needs human review — partial check confirmed, visual check needed ({ids}): {group['reason']}")
    if len(issue_groups) > 3:
        extra = sum(g["count"] for g in issue_groups[3:])
        lines.append(f"Additional attention items affect {extra} more case(s).")

    boundaries = []
    if counts["NOT_RUN"]:
        boundaries.append(f"{counts['NOT_RUN']} case{'s' if counts['NOT_RUN'] != 1 else ''} in this run did not finish")
    if unrun_automated:
        ids = _case_ref_list(unrun_automated, limit=5)
        boundaries.append(f"{len(unrun_automated)} automated case{'s' if len(unrun_automated) != 1 else ''} not run ({ids})")
    if manual_cases:
        ids = _case_ref_list(manual_cases, limit=5)
        boundaries.append(f"{len(manual_cases)} manual case{'s' if len(manual_cases) != 1 else ''} require separate verification ({ids})")
    if boundaries:
        lines.append("Not covered in this run: " + "; ".join(boundaries) + ".")

    if not terminal:
        lines.append("Run is still in progress; conclusions reflect events recorded so far.")
    elif not lines:
        lines.append("No verification results were recorded in this run.")
    return lines


def build_summary(
    events,
    *,
    run_name="",
    directory=None,
    suite=None,
    reviewed=None,
    manual_reviewed=None,
    state=None,
    launcher=None,
    report=None,
):
    """Build the canonical structured summary for one run."""
    suite = suite or {}
    suite_cases = suite.get("cases") or {}
    reviewed = dict(reviewed or {})
    manual_reviewed = dict(manual_reviewed or {})
    run_event = next((e for e in events if e.get("kind") == "run"), None)
    end_event = next((e for e in reversed(events) if e.get("kind") == "end"), None)

    resolved_state = state or (end_event.get("detail") if end_event else ("Running" if run_event else "Completed"))
    terminal = resolved_state in TERMINAL_STATES or end_event is not None

    started_at = (run_event or {}).get("time") or (events[0].get("time") if events else "")
    ended_at = (end_event or {}).get("time") or (events[-1].get("time") if events else "")
    total_duration = duration_seconds(started_at, ended_at) if (started_at and ended_at) else None

    planned = []
    seen_cases = set()
    for event in events:
        if event.get("kind") == "plan" and event.get("case") and event["case"] not in seen_cases:
            seen_cases.add(event["case"])
            planned.append((event["case"], event.get("title") or ""))
    for event in events:
        cid = event.get("case") or ""
        if cid and cid not in seen_cases and event.get("kind") in ("case", "result"):
            seen_cases.add(cid)
            planned.append((cid, suite_cases.get(cid, {}).get("title") or cid))

    active_case = next((e.get("case") for e in reversed(events) if e.get("kind") == "case"), "")

    counts = {
        "total": len(planned),
        "PASS": 0,
        "FAIL": 0,
        "BLOCKED": 0,
        "UNVERIFIED": 0,
        "NOT_RUN": 0,
        "RUNNING": 0,
        "QUEUED": 0,
        "reviewed": 0,
    }

    cases = []
    for case_id, plan_title in planned:
        case_def = suite_cases.get(case_id) or {}
        case_events = [e for e in events if e.get("case") == case_id]
        step_defs = case_def.get("steps") or []
        setup_steps = {s.get("id") for s in step_defs if s.get("setup")}

        recorded_steps = [e for e in case_events if e.get("kind") == "step"]
        step_ids = [s.get("id") for s in step_defs] + [
            e.get("step") for e in recorded_steps if e.get("step") not in {s.get("id") for s in step_defs}
        ]
        result_event = next((e for e in reversed(case_events) if e.get("kind") == "result"), None)
        case_started = next((e.get("time") for e in case_events if e.get("kind") == "case"), "")
        case_ended = (result_event or {}).get("time") or (case_events[-1].get("time") if case_events else "")
        case_duration = duration_seconds(case_started, case_ended) if (case_started and result_event) else None

        if result_event:
            status = result_event.get("status") or "BLOCKED"
        elif not terminal and case_id == active_case:
            status = "RUNNING"
        elif not terminal:
            status = "QUEUED"
        else:
            status = "NOT_RUN"

        if status in counts:
            counts[status] += 1

        deciding_step = (result_event or {}).get("step") or (recorded_steps[-1].get("step") if recorded_steps else "")
        step_index = (step_ids.index(deciding_step) + 1) if deciding_step in step_ids else None

        step_event = next((e for e in reversed(recorded_steps) if e.get("step") == deciding_step), None)
        step_def = next((s for s in step_defs if s.get("id") == deciding_step), None)
        expected = (
            (step_event or {}).get("expected")
            or (step_def or {}).get("expected")
            or case_def.get("expected")
            or ""
        )
        action = (
            (step_event or {}).get("action")
            or (step_def or {}).get("action")
            or case_def.get("action")
            or ""
        )

        findings = extract_case_findings(events, case_id)
        observations = extract_case_observations(events, case_id, setup_steps=setup_steps)
        verdict_detail = ((result_event or {}).get("detail") or "").strip()

        if status == "PASS":
            if verdict_detail and verdict_detail not in PASS_BOILERPLATE:
                conclusion = verdict_detail
                conclusion_source = "result"
            else:
                observed_line = pass_summary_detail(
                    events, case_id, setup_steps=setup_steps, step_id=deciding_step or None
                )
                if observed_line:
                    conclusion = observed_line
                    conclusion_source = "finding" if findings else "observed"
                elif case_def.get("method") == "headless" or verdict_detail == "Pack runner exited with 0. See runner.log.":
                    conclusion = "Passed (script exited 0; no specific observation recorded)."
                    conclusion_source = "boilerplate"
                else:
                    conclusion = "Passed (declared checks matched; no additional observation recorded)."
                    conclusion_source = "boilerplate"
        elif status in ("RUNNING", "QUEUED"):
            latest_obs = next((e.get("detail") for e in reversed(case_events) if e.get("kind") == "observed"), "")
            conclusion = latest_obs or ("Running…" if status == "RUNNING" else "Queued in this run.")
            conclusion_source = "observed"
        else:
            conclusion = verdict_detail or STATUS_LABELS.get(status, status)
            conclusion_source = "result"

        raw_images = [e for e in case_events if e.get("kind") == "image" and e.get("file")]
        primary_step = deciding_step if any((e.get("step") or "") == deciding_step for e in raw_images) else (
            raw_images[-1].get("step") or "" if raw_images else ""
        )
        images = [
            {
                "step": e.get("step") or "",
                "side": e.get("side") or "screen",
                "file": e["file"],
                "primary": (e.get("step") or "") == primary_step,
            }
            for e in raw_images
        ]
        evidence_files = _case_evidence_files(case_id, case_events, directory)
        notes = [
            item["detail"] for item in observations
            if item["phase"] == "evidence" and not item["file"] and item["detail"]
        ]

        review = reviewed.get(case_id)
        if review:
            counts["reviewed"] += 1

        cases.append({
            "case": case_id,
            "title": case_def.get("title") or plan_title or case_id,
            "group": case_def.get("group") or "",
            "status": status,
            "review": review,
            "reviewLabel": REVIEW_LABELS.get(review, "") if review else "",
            "step": deciding_step,
            "stepIndex": step_index,
            "stepCount": len(step_ids),
            "durationSeconds": case_duration,
            "expected": expected,
            "action": action,
            "conclusion": conclusion,
            "conclusionSource": conclusion_source,
            "verdictDetail": verdict_detail,
            "findings": findings,
            "observations": observations,
            "images": images,
            "evidenceFiles": evidence_files,
            "notes": notes,
        })

    mode = (run_event or {}).get("mode")
    excluded = []
    unrun_automated = []
    manual_cases = []
    for case_id, case_def in suite_cases.items():
        if case_id in seen_cases:
            continue
        is_auto = is_automated_case(case_def)
        is_headless = (case_def or {}).get("method") == "headless"
        if is_auto:
            item = {
                "case": case_id,
                "title": case_def.get("title") or case_id,
                "group": case_def.get("group") or "",
                "method": case_def.get("method") or "simulator",
            }
            if mode in {"native", "headless"} and is_headless != (mode == "headless"):
                item["reason"] = ("Native UI is not exercised in headless mode." if mode == "headless" else
                                  "Headless cases are not selected in native mode.")
                excluded.append(item)
            else:
                unrun_automated.append(item)
        else:
            review = manual_reviewed.get(case_id)
            manual_cases.append({
                "case": case_id,
                "title": case_def.get("title") or case_id,
                "group": case_def.get("group") or "",
                "method": case_def.get("method") or "",
                "basis": case_def.get("basis") or "",
                "review": review,
                "reviewLabel": REVIEW_LABELS.get(review, "") if review else "",
            })

    not_in_run = [*unrun_automated, *excluded, *manual_cases]

    if suite_cases:
        total_automated = len(cases) + len(unrun_automated)
    else:
        total_automated = (run_event or {}).get("totalAutomated") or len(cases)

    if unrun_automated:
        scope = "single" if len(cases) == 1 else "partial"
    elif suite_cases:
        scope = "all"
    else:
        scope = (run_event or {}).get("scope") or "unknown"

    if scope == "all":
        scope_label = f"Full automated scope ({len(cases)} case{'s' if len(cases) != 1 else ''})" if cases else "Full scope"
    elif scope == "single":
        scope_label = f"Single-case run (1 of {total_automated} automated)"
    elif scope == "partial":
        scope_label = f"Partial run ({len(cases)} of {total_automated} automated)"
    else:
        scope_label = "Run scope unknown"
    if mode:
        scope_label = f"{mode.capitalize()} mode · {scope_label}"

    outcome, headline = _headline_and_outcome(
        counts, len(cases), resolved_state, terminal,
        scope=scope, unrun_count=len(unrun_automated),
    )
    title = (run_event or {}).get("title") or suite.get("title") or run_name or "Run summary"
    issue_groups = _group_issues(cases)
    takeaway = _build_takeaway(cases, counts, issue_groups, unrun_automated, manual_cases, scope, terminal)

    if excluded:
        headline += f" · {len(excluded)} outside {mode} mode"
        takeaway.append(f"Not selected in {mode} mode: {_case_ref_list(excluded)}. {excluded[0]['reason']}")

    case_status_map = {item["case"]: item["status"] for item in cases}
    case_status_map.update({item['case']: 'OUT_OF_MODE' for item in excluded})
    for m in manual_cases:
        case_status_map.setdefault(m["case"], "MANUAL")
    for u in unrun_automated:
        case_status_map.setdefault(u["case"], "NOT_RUN")
    coverage = []
    if isinstance(suite.get("coverage"), list):
        for entry in suite["coverage"]:
            if not isinstance(entry, dict):
                continue
            cov_cases = [
                {"case": cid, "status": case_status_map.get(cid, "NOT_RUN")}
                for cid in (entry.get("cases") or [])
            ]
            coverage.append({"change": entry.get("change", ""), "cases": cov_cases})

    context = {
        "targets": {} if mode == "headless" else _resolve_targets_context(events, suite),
        "head": (run_event or {}).get("head") or suite.get("head") or "",
        "scope": scope,
        "scopeLabel": scope_label,
        "mode": mode,
        "totalAutomated": total_automated,
        "selectedAutomated": len(cases),
    }

    if directory is not None:
        root = Path(directory)
        has_report = (root / "report.md").is_file() if report is None else bool(report)
        has_launcher = (root / "runner.log").is_file() if launcher is None else bool(launcher)
    else:
        has_report = bool(report)
        has_launcher = bool(launcher)

    return {
        "run": run_name,
        "title": title,
        "ticket": suite.get("ticket") or "",
        "state": resolved_state,
        "terminal": terminal,
        "startedAt": started_at,
        "endedAt": ended_at,
        "durationSeconds": total_duration,
        "outcome": outcome,
        "headline": headline,
        "counts": counts,
        "context": context,
        "takeaway": takeaway,
        "issueGroups": issue_groups,
        "cases": cases,
        "unrunAutomated": unrun_automated,
        "excludedByMode": excluded,
        "manualCases": manual_cases,
        "notInRun": not_in_run,
        "coverage": coverage,
        "files": {
            "report": has_report,
            "launcher": has_launcher,
        },
    }


def _evidence_markdown_links(case_item):
    links = []
    for img in case_item.get("images") or []:
        label = f"{img['side']} screenshot" if img.get("side") else "screenshot"
        links.append(f"[{label}]({img['file']})")
    for item in case_item.get("evidenceFiles") or []:
        links.append(f"[{item['label']}]({item['file']})")
    for note in case_item.get("notes") or []:
        links.append(note)
    return links


def _format_targets_line(targets):
    parts = []
    for side, info in (targets or {}).items():
        if not isinstance(info, dict):
            continue
        bundle = info.get("bundle") or ""
        device = info.get("device") or ""
        platform = info.get("platform") or ""
        desc = bundle or side
        extras = [x for x in (device, platform if not device else "") if x]
        if extras:
            desc += f" ({', '.join(extras)})"
        parts.append(f"{side}: `{desc}`")
    return ", ".join(parts)


def render_markdown(summary, *, exported_at=None):
    """Render a structured run summary into a clean, self-contained Markdown report."""
    lines = [f"# {summary['title']}", ""]
    if exported_at:
        lines.extend([f"Reviewed report · Exported {exported_at}", ""])
    context = summary.get("context") or {}
    if context.get("catalogNotice"):
        lines.extend([context["catalogNotice"], ""])
    meta = []
    if summary.get("run"):
        meta.append(f"**Run:** `{summary['run']}`")
    if summary.get("state"):
        meta.append(f"**State:** {summary['state']}")
    dur = format_duration(summary.get("durationSeconds"))
    if dur:
        meta.append(f"**Duration:** {dur}")
    if context.get("scopeLabel"):
        meta.append(f"**Scope:** {context['scopeLabel']}")
    if meta:
        lines.append("- " + " · ".join(meta))

    target_str = _format_targets_line(context.get("targets"))
    head = (context.get("head") or "").strip()
    env_bits = []
    if target_str:
        env_bits.append(f"**Targets:** {target_str}")
    if head:
        env_bits.append(f"**Commit:** `{head[:10]}`")
    if env_bits:
        lines.append("- " + " · ".join(env_bits))

    total = summary["counts"]["total"]
    lines.append(f"- **Summary:** {summary['headline']}" + (f" ({total} in run)" if total else ""))

    takeaway = summary.get("takeaway") or []
    if takeaway:
        lines.extend(["", "## Summary", ""])
        for bullet in takeaway:
            lines.append(f"- {bullet}")

    lines.append("")
    cases = summary.get("cases") or []
    lines.append("| Case | Title | Verdict | Observed / Conclusion | Evidence |")
    lines.append("| --- | --- | --- | --- | --- |")
    for item in cases:
        verdict = item["status"]
        if item.get("reviewLabel"):
            verdict = f"{verdict} ({item['reviewLabel']})"
        evidence_links = _evidence_markdown_links(item)
        evidence_cell = ", ".join(evidence_links) if evidence_links else "—"
        lines.append(
            f"| {_clean_cell(item['case'])} | {_clean_cell(item['title'])} | {_clean_cell(verdict)} "
            f"| {_clean_cell(item['conclusion'])} | {_clean_cell(evidence_cell)} |"
        )

    attention = [item for item in cases if item["status"] in ATTENTION_STATUSES]
    if attention:
        lines.extend(["", "## Needs attention"])
        shared = [g for g in (summary.get("issueGroups") or []) if g.get("count", 0) >= 2]
        if shared:
            lines.append("")
            for g in shared:
                lines.append(
                    f"- **{g['status']} ({g['count']} cases: {', '.join(g['cases'])}):** "
                    f"{g['reason']} — {g['actionHint']}"
                )
        for item in attention:
            lines.extend(_render_case_section(item))

    detailed = [
        item for item in cases
        if item["status"] not in ATTENTION_STATUSES
        and (
            item.get("findings")
            or item.get("observations")
            or item.get("images")
            or item.get("evidenceFiles")
            or item.get("expected")
        )
    ]
    if detailed:
        lines.extend(["", "## Verified" if all(i["status"] == "PASS" for i in detailed) else "## Case details"])
        for item in detailed:
            lines.extend(_render_case_section(item))

    unrun_auto = summary.get("unrunAutomated") or []
    manual_cases = summary.get("manualCases") or []
    coverage = summary.get("coverage") or []
    excluded = summary.get("excludedByMode") or []
    if unrun_auto or excluded or manual_cases or coverage:
        lines.extend(["", "## Coverage boundaries"])
        if excluded:
            lines.extend(["", "### Not selected in this mode", ""])
            lines.extend(f"- `{item['case']}` · {item['title']} — {item['reason']}" for item in excluded)
        if unrun_auto:
            lines.extend(["", "### Automated cases not in this run", ""])
            for item in unrun_auto:
                lines.append(f"- `{item['case']}` · {item['title']}")
        if manual_cases:
            lines.extend(["", "### Manual / separate checks", ""])
            for item in manual_cases:
                tags = [t for t in (item.get("method"), item.get("reviewLabel")) if t]
                suffix = f" ({', '.join(tags)})" if tags else ""
                lines.append(f"- `{item['case']}` · {item['title']}{suffix}")
        if coverage:
            lines.extend(["", "### Coverage map", ""])
            for entry in coverage:
                statuses = ", ".join(f"`{c['case']}`: {c['status']}" for c in entry.get("cases") or [])
                lines.append(f"- **{entry['change']}** — {statuses or 'No mapped cases'}")

    reviewed_rows = [
        f"- {item['case']} · Done · {item['reviewLabel']}"
        for item in cases
        if item.get("reviewLabel")
    ]
    if reviewed_rows:
        lines.extend(["", "## Human review", "", *sorted(reviewed_rows)])

    return "\n".join(lines) + "\n"


def _render_case_section(item):
    lines = ["", f"### {item['case']} · {item['title']} ({item['status']})", ""]
    step_bits = []
    if item.get("step"):
        pos = f" ({item['stepIndex']}/{item['stepCount']})" if item.get("stepIndex") and item.get("stepCount") else ""
        step_bits.append(f"`{item['step']}`{pos}")
    dur = format_duration(item.get("durationSeconds"))
    if dur:
        step_bits.append(dur)
    if item.get("reviewLabel"):
        step_bits.append(f"Reviewed: {item['reviewLabel']}")
    if step_bits:
        lines.append("- **Step:** " + " · ".join(step_bits))
    if item.get("expected"):
        lines.append(f"- **Expected:** {item['expected']}")
    lines.append(f"- **Conclusion:** {item['conclusion']}")

    findings = item.get("findings") or []
    if findings:
        lines.append("- **Findings:**")
        for f in findings:
            prefix = f"[{f['status'].upper()}] " if f.get("status") else ""
            body = _finding_summary_text(f)
            ev = f" (evidence: {f['evidence']})" if f.get("evidence") else ""
            lines.append(f"  - {prefix}{body}{ev}")

    obs_lines = []
    for obs in item.get("observations") or []:
        if obs.get("phase") == "finding":
            continue  # Listed in Findings above.
        detail = obs.get("detail") or ""
        if not detail or obs.get("file"):
            continue  # Listed cleanly under Evidence links below.
        if detail == item["conclusion"] and len(item.get("observations") or []) == 1:
            continue
        prefix = f"`{obs['step']}`" + (" (setup)" if obs.get("setup") else "") + ": " if obs.get("step") else ""
        obs_lines.append(f"  - {prefix}{detail}")
    if obs_lines:
        lines.append("- **Observed:**")
        lines.extend(obs_lines)

    evidence_links = _evidence_markdown_links(item)
    if evidence_links:
        lines.append("- **Evidence:** " + ", ".join(evidence_links))
    return lines
