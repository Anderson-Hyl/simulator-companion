# Packs

A pack holds what one app needs beyond accessibility checks: probes that read the app's state, procedures that perform multi-step actions with their own evidence, and the app facts an agent needs. Packs live in `~/.local/share/simulator-companion/packs/<name>/`, outside every project, and a workspace names its pack in `companion.json`. Start one with `companion new-pack <name>`.

A catalog that uses only `commands` and element or screen `checks` needs no pack.

## Files

| file | called as | answers |
| --- | --- | --- |
| `probe.py` | `probe.py <name> <case> <step>` | readiness: `{"state": "ready" \| "missing" \| "conflict" \| "pending", "detail": "...", "resource": "..."}` (`resource` with `conflict`) |
| | `probe.py <name> <case> <step> mark <side>` | before the action: `{"cursor": <int or string>}` |
| | `probe.py <name> <case> <step> observe <side>` | reads `{"cursor": ...}` on stdin: `{"state": "match" \| "mismatch" \| "pending", "detail": "..."}` |
| `step.py` | `step.py <procedure> <case> <step>` | exit 0 done; 1 the app did the wrong thing (FAIL); 2 blocked; 3 the driver is gone (the run stops). The last printed line is the reason. |
| `prepare.sh` | after the drivers are ready, before each run and each side chat attachment | e.g. location feeds |
| `README.md` | read by agents | app facts, known covering screens, pitfalls |

`detail` is shown on the page as the step's evidence, so write it as a plain observation with its source ("HealthKit reports workout 1A2B… running").

## Environment

`RUN_DIR` (the run folder; save logs and proofs as `<case>-<step>-*.{log,txt,json}` there so the page and side chat can link them), `PHONE_UDID`, `WATCH_UDID`, `PHONE_BUNDLE`, `WATCH_BUNDLE`, `E2E_SIDES`, `DRIVER_ROOT`, `E2E_FIXTURE_DIR`, `COMPANION_ENGINE`, `COMPANION_WORKSPACE`, `COMPANION_PACK`. `PYTHONPATH` includes the engine and the pack.

## packkit

`engine/packkit.py` gives packs `drive(side, action, **fields)`, `tree(side)`, `has(snapshot, label)`, `until(predicate, seconds, error)`, `screen_words(image)` (text in a screenshot), the exceptions `Blocked`, `Mismatch`, `Unproven`, `Offline`, `procedure(main)` (maps them to the exit codes) and `answer(value)` (prints a probe's JSON). `timeline.append_event` and `screen_evidence.on_screen` are importable too.

## Patterns that held up

- **Build the scenario, not just check it.** A readiness probe that finds a prerequisite missing names the specific cause (a sheet covers the screen, a switch is off, the other device has not joined), and the step's procedure rebuilds it with a known, safe action. Answer BLOCKED only for a cause or screen you do not recognise, and the runner captures every screen.
- **A table of known covering screens.** Screens left behind by earlier cases or by people (summaries, tips, cards, editors, dialogs) each get a recognition rule and a safe close action. Close known ones before deciding anything, stop on any other covering screen, and replay the rules over saved accessibility trees when you change them.
- **Fix the mechanism.** When a step fails on one screen, change the rule that let it fail (the driver's on-screen check, the readiness probe, the covering-screen table), so the same failure cannot happen on another screen.
- **Evidence after the action.** Outcome probes take a cursor before the action (log offset, file size, time) and accept only later evidence, so an earlier success cannot pass for this one.
- **Tests without simulators.** Keep a `tests/` folder that runs procedures and probes against doubles of `drive`, `tree` and the logs.
