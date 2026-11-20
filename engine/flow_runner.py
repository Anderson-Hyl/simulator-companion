"""Execute a workspace's catalog of cases on the simulators and record the evidence of each step."""
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import time

from owned_fixtures import confirm_resolution, reserve_resolution
import paths
import simulator_lock
import workspace as workspaces
from timeline import append_event
from screen_evidence import ObservationUnavailable, on_screen

SCRIPTS = paths.ENGINE
ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
SIDES = {"phone", "watch"}


class ActionUnavailable(RuntimeError):
    pass


def runnable(case):
    return case["method"] == "simulator" and case["basis"] in {"confirmed", "derived"} and bool(case.get("steps"))


def validate_layouts(layouts, location):
    if not isinstance(layouts, list) or not layouts:
        raise ValueError(f"{location} needs at least one screen layout")
    for layout in layouts:
        if not isinstance(layout, list) or not layout:
            raise ValueError(f"{location} needs nonempty screen layouts")
        for marker in layout:
            if (not isinstance(marker, dict) or set(marker) - {"role","label","identifier","value"}
                    or not ({"label","identifier"} & marker.keys())
                    or not all(isinstance(v,str) and v.strip() for v in marker.values())):
                raise ValueError(f"{location} needs exact accessibility markers")


def validate(plan):
    def require(condition, message):
        if not condition:
            raise ValueError(message)

    def string(value):
        return isinstance(value, str) and bool(value.strip())

    require(string(plan.get("title")), "Missing title")
    # The ticket and the commits under test are optional: a bug may have no ticket, a project no git.
    for key in ("ticket", "base", "head"):
        require(key not in plan or string(plan[key]), f"Invalid {key}")
    targets = plan.get("targets", {})
    require(targets and set(targets) <= SIDES, "Declare the required phone or watch app bundle IDs in targets")
    require(all(isinstance(b, str) and re.fullmatch(r"[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+", b) for b in targets.values()), "Invalid app bundle ID")
    decisions = plan.get("decisions", {})
    for key, decision in decisions.items():
        require(ID.fullmatch(key) and string(decision.get("question")), f"Invalid decision {key}")
        if decision.get("answer"):
            require(string(decision.get("source")), f"{key} needs a source for its answer")
    require(isinstance(plan.get("cases"), dict) and plan["cases"], "Include at least one case")
    for case_id, case in plan["cases"].items():
        require(ID.fullmatch(case_id), f"Invalid case ID {case_id}")
        for key in ("group", "title", "precondition", "action", "expected", "source"):
            require(string(case.get(key)), f"{case_id} needs {key}")
        require(case.get("basis") in {"confirmed", "derived", "needs-decision", "observation"}, f"{case_id} needs an expectation basis")
        require(case.get("method") in {"simulator", "manual", "device", "sequence"}, f"{case_id} needs a coverage method")
        if case["basis"] == "derived":
            require(string(case.get("rationale")), f"{case_id} needs the derivation from its source")
        key = case.get("decision")
        if key or case["basis"] == "needs-decision":
            require(key in decisions, f"{case_id} needs a linked decision")
            require(bool(decisions[key].get("answer")) == (case["basis"] != "needs-decision"), f"{case_id} conflicts with the recorded decision")
        steps = case.get("steps", [])
        if case["method"] == "simulator" and case["basis"] in {"confirmed","derived"}:
            require(isinstance(steps, list) and steps, f"{case_id} needs runnable steps or a different coverage method")
        if runnable(case):
            require(any(not s.get("setup") and (s.get("checks") or s.get("procedure") or
                        (s.get("review") and s.get("capture"))) for s in steps), f"{case_id} needs observable outcome evidence")
        seen = set()
        for step in steps:
            name = step.get("id", "")
            require(ID.fullmatch(name) and name not in seen, f"{case_id} needs unique step IDs")
            seen.add(name)
            require(all(string(step.get(k)) for k in ("action", "expected")), f"{case_id}/{name} needs action and expectation")
            if runnable(case):
                require(step.get("checks") or step.get("review") or step.get("procedure") or step.get("readiness"), f"{case_id}/{name} needs an observable check or visual review")
                if step.get("setup"):
                    require(step.get("checks") or step.get("procedure") or step.get("readiness"), f"{case_id}/{name} needs a verified prerequisite before proceeding")
            if "procedure" in step:
                require(isinstance(step["procedure"], str) and ID.fullmatch(step["procedure"]) and not step.get("commands"),
                        f"{case_id}/{name} needs a named procedure that owns the UI action and its evidence")
            for cmd in step.get("commands", []):
                require(cmd.get("on") in targets and cmd.get("action") in {"tap","longPress","reveal","swipe","drag","type","crown"}, f"{case_id}/{name} has an unsupported UI action")
            for check in step.get("checks", []):
                require(check.get("on") in targets, f"{case_id}/{name} needs a declared observation target")
                if "visualFallback" in check:
                    require(string(check["visualFallback"]), f"{case_id}/{name} needs a visible fact for fallback review")
                if "probe" in check:
                    require(string(check["probe"]) and ID.fullmatch(check["probe"])
                            and set(check) <= {"on","probe","mode","within","visualFallback"}
                            and check.get("mode") in ("current","after-action")
                            and type(check.get("within",10)) in (int,float) and 0 < check.get("within",10) <= 240,
                            f"{case_id}/{name} needs a named outcome probe, mode and positive observation window")
                    if check["mode"] == "after-action":
                        require(not step.get("setup") and (step.get("commands") or step.get("procedure")),
                                f"{case_id}/{name} needs an action for fresh outcome evidence")
                elif "layouts" in check:
                    layouts = check["layouts"]
                    require(string(check.get("screen")) and set(check) <= {"on","screen","layouts","within","visualFallback"},
                            f"{case_id}/{name} needs a named screen check")
                    validate_layouts(layouts, f"{case_id}/{name}")
                else:
                    require(type(check.get("exists")) is bool and "screen" not in check and
                            sum(string(check.get(k)) for k in ("identifier","label","contains")) == 1, f"{case_id}/{name} needs a specific visibility check")
                require(type(check.get("within", 10)) in (int, float) and 0 <= check.get("within", 10) <= 240, f"{case_id}/{name} has an invalid observation window")
            if "readiness" in step:
                rule = step["readiness"]
                require(step.get("setup") is True and isinstance(rule,dict), f"{case_id}/{name} can reuse only a setup step")
                if "probe" in rule:
                    require(string(rule["probe"]) and ID.fullmatch(rule["probe"]) and set(rule) <= {"probe","within","resolveConflict"}
                            and ("resolveConflict" not in rule or (string(rule["resolveConflict"]) and ID.fullmatch(rule["resolveConflict"])))
                            and type(rule.get("within",15)) in (int,float) and 0 < rule.get("within",15) <= 240,
                            f"{case_id}/{name} needs a named, bounded readiness probe")
                else:
                    checks = step.get("checks",[])
                    require(set(rule) == {"missingLayouts"} and len(checks) == 1 and "layouts" in checks[0],
                            f"{case_id}/{name} needs one ready screen and its known missing layouts")
                    validate_layouts(rule["missingLayouts"], f"{case_id}/{name}")
            require(set(step.get("capture", [])) <= set(targets), f"{case_id}/{name} captures an undeclared target")
            if step.get("review"):
                require(step.get("capture") and string(step["review"]), f"{case_id}/{name} needs an image and a review instruction")

    for item in plan.get("coverage", []):
        require(string(item.get("change")), "Each coverage entry needs a diff path or symbol and its effect")
        ids = item.get("cases", [])
        require(isinstance(ids, list) and all(k in plan["cases"] for k in ids), "Coverage references an unknown case")
        require(ids or string(item.get("reason")), "An uncovered change needs a reason")


def simctl(*args):
    return subprocess.check_output(["xcrun", "simctl", *args], text=True)


def devices(targets, configured=None):
    """The simulator for each target side: from PHONE_UDID/WATCH_UDID, then the workspace, then the one booted match."""
    configured = configured or {}
    chosen = {}
    if set(targets) == SIDES:
        pairs = json.loads(simctl("list", "--json", "pairs"))["pairs"].values()
        candidates = [{s: p[s] for s in targets} for p in pairs]
    else:
        side = next(iter(targets))
        runtime = ".iOS-" if side == "phone" else ".watchOS-"
        available = json.loads(simctl("list", "--json", "devices", "available"))["devices"]
        candidates = [{side: d} for name, items in available.items() if runtime in name for d in items
                      if d.get("isAvailable", True) and (side != "phone" or ".iPhone-" in d.get("deviceTypeIdentifier",""))]
    wanted = {s: os.environ.get(s.upper()+"_UDID") or configured.get(s) for s in targets}
    candidates = [p for p in candidates if all((wanted[s] or d["udid"]) == d["udid"] for s,d in p.items())]
    booted = [p for p in candidates if all(d["state"] == "Booted" for d in p.values())]
    choices = booted or candidates
    if len(choices) != 1:
        raise ValueError("Select the simulators in the workspace's companion.json (simulators) or with "
                         + " and ".join(s.upper()+"_UDID" for s in targets) + ".")
    for side, device in choices[0].items():
        chosen[side] = device["udid"]
    return chosen


def driver_env(plan, run_dir, workspace):
    """The variables the drivers, probes and procedures need for the selected simulators."""
    selected = devices(plan["targets"], workspace.simulators)
    # One driver build per simulator set, shared by every workspace that uses those simulators.
    work = paths.CACHE/"drivers"/"-".join(selected[s] for s in sorted(selected))
    pack = workspace.pack
    variables = dict(RUN_DIR=str(Path(run_dir).resolve()), E2E_WORK=str(work), DRIVER_ROOT=str(work/"control"),
                     E2E_SIDES=" ".join(selected), E2E_FIXTURE_DIR=str(workspace.fixtures/work.name),
                     COMPANION_ENGINE=str(SCRIPTS), COMPANION_WORKSPACE=str(workspace.directory),
                     PYTHONPATH=os.pathsep.join(filter(None,[str(SCRIPTS),str(pack) if pack else "",os.environ.get("PYTHONPATH")])))
    if pack:
        variables["COMPANION_PACK"] = str(pack)
    for side, udid in selected.items():
        variables[side.upper()+"_UDID"] = udid
        variables[side.upper()+"_BUNDLE"] = plan["targets"][side]
    return selected, variables


def driver_connection():
    return SCRIPTS/"ready-drivers.sh"


def pack_script(env, name):
    """A probe or procedure script from the workspace's pack. validate_pack checks it exists before a run."""
    return str(Path(env["COMPANION_PACK"])/name)


def validate_pack(plan, workspace):
    """Cases that name probes or procedures need a pack that provides them."""
    needs = set()
    for case in plan["cases"].values():
        for step in case.get("steps", []):
            readiness = step.get("readiness", {})
            if step.get("procedure") or readiness.get("resolveConflict"):
                needs.add("step.py")
            if "probe" in readiness or any("probe" in check for check in step.get("checks", [])):
                needs.add("probe.py")
    pack = workspace.pack
    missing = sorted(name for name in needs if not pack or not (pack/name).is_file())
    if missing:
        raise ValueError("The catalog uses probes or procedures, but the workspace's pack "
                         + (f"({pack}) " if pack else "is not set and ") + "lacks " + ", ".join(missing) + ".")


def read_screen(side, drive):
    response = drive(side, {"action":"tree"})
    if not response.get("file"):
        raise ObservationUnavailable(f"The {side} driver returned no accessibility snapshot.")
    try:
        return Path(response["file"]).read_text()
    except (OSError, UnicodeError) as error:
        raise ObservationUnavailable(f"The {side} accessibility snapshot could not be read.") from error


def read_probe(args, env, timeout, *, payload=None):
    try:
        result = subprocess.run([sys.executable, pack_script(env, "probe.py"), *args], env=env,
                                input=json.dumps(payload) if payload is not None else None, capture_output=True,
                                text=True, check=True, timeout=max(.01,timeout))
        observation = json.loads(result.stdout)
        if isinstance(observation,dict):
            return observation
    except (OSError,subprocess.SubprocessError,ValueError) as error:
        raise ObservationUnavailable(f"Could not read evidence from ‘{args[0]}’.") from error
    raise ObservationUnavailable(f"Invalid evidence from ‘{args[0]}’.")


def outcome_cursors(step, case, env):
    cursors = {}
    for index, check in enumerate(step.get("checks", [])):
        if "probe" in check and check["mode"] == "after-action":
            args = [check["probe"],case,step["id"],"mark",check["on"]]
            cursor = read_probe(args,env,check.get("within",10),payload={}).get("cursor")
            if not ((type(cursor) is int and cursor >= 0) or (isinstance(cursor,str) and cursor.strip())):
                raise ObservationUnavailable(f"No pre-action cursor from ‘{check['probe']}’.")
            cursors[index] = cursor
    return cursors


def observe_outcome(check, case, step_id, env, cursor):
    args = [check["probe"],case,step_id,"observe",check["on"]]
    deadline = time.monotonic() + check.get("within",10)
    source = f"{check['on'].title()} · {check['probe']} · "
    detail = "No conclusive observation within the time limit."
    while time.monotonic() < deadline:
        result = read_probe(args,env,deadline-time.monotonic(),payload={"cursor":cursor})
        state, detail = result.get("state"), result.get("detail")
        if not isinstance(detail,str) or not detail.strip():
            raise ObservationUnavailable(source + "Missing evidence detail.")
        if state in ("match","mismatch"):
            return state == "match", source + detail
        if state != "pending":
            raise ObservationUnavailable(source + detail)
        time.sleep(min(.25,max(0,deadline-time.monotonic())))
    raise ObservationUnavailable(source + detail)


def probe_readiness(rule, case, step_id, env):
    deadline = time.monotonic() + rule.get("within",15)
    while time.monotonic() < deadline:
        observation = read_probe([rule["probe"],case,step_id],env,deadline-time.monotonic())
        if not isinstance(observation.get("detail"),str) or not observation["detail"].strip():
            raise ObservationUnavailable("The readiness probe returned no usable evidence.")
        state = observation.get("state")
        if state in ("ready","missing","conflict"):
            return observation
        if state != "pending":
            raise ObservationUnavailable(observation["detail"])
        time.sleep(min(.5,max(0,deadline-time.monotonic())))
    raise ObservationUnavailable(f"Prerequisite ‘{rule['probe']}’ is still pending. No setup action was repeated.")


def setup_readiness(step, case, env, drive, observed):
    rule = step["readiness"]
    if "probe" in rule:
        observation = probe_readiness(rule, case, step["id"], env)
        if observation["state"] == "conflict":
            operation = rule.get("resolveConflict")
            if not operation:
                raise ObservationUnavailable(observation["detail"] + " No transition is declared for this conflict.")
            resource = observation.get("resource")
            reserve_resolution(env["E2E_FIXTURE_DIR"],resource,operation)
            observed("Leaving the previous test scenario. " + observation["detail"])
            try:
                result = subprocess.run([sys.executable,pack_script(env, "step.py"),operation,case,step["id"]],
                                        env=dict(env,E2E_CONFLICT_RESOURCE=resource),capture_output=True,text=True,timeout=90)
            except (OSError,subprocess.SubprocessError) as error:
                raise ObservationUnavailable("The cleanup outcome is unknown. No new setup was started.") from error
            if result.returncode:
                reason = result.stdout.strip() or result.stderr.strip() or "Cleanup did not confirm completion."
                raise ObservationUnavailable(reason.splitlines()[-1])
            observation = probe_readiness(rule,case,step["id"],env)
            if observation["state"] == "conflict":
                raise ObservationUnavailable("A conflicting scenario is still present. No new setup was started.")
            confirm_resolution(env["E2E_FIXTURE_DIR"],resource)
            observed("Verified the transition out of the previous scenario. " + observation["detail"])
        return observation["state"] == "ready", observation["detail"]
    check = step["checks"][0]
    snapshot = read_screen(check["on"],drive)
    ready = on_screen(snapshot,check["layouts"])
    missing = on_screen(snapshot,rule["missingLayouts"])
    if ready == missing:
        raise ObservationUnavailable(f"The current {check['on']} screen cannot establish whether ‘{check['screen']}’ is ready.")
    return ready, check["screen"] + (" is already visible." if ready else " has a recognized starting screen.")


def check_step(check, drive):
    side = check["on"]
    selector = {k:v for k,v in check.items() if k in {"identifier", "label", "contains"}}
    deadline = time.monotonic() + check.get("within", 10)
    while True:
        if "layouts" in check:
            snapshot = read_screen(side,drive)
            matched = on_screen(snapshot, check["layouts"])
        else:
            response = drive(side, dict(action="exists", timeout=0, onScreen=check["exists"], **selector))
            if response["message"] not in {"true", "false"}:
                raise RuntimeError("Invalid visibility response from the UI runner.")
            matched = (response["message"] == "true") == check["exists"]
        if matched:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.25)


def execute(plan, selected, directory, workspace):
    def emit(kind, case="", step="", **fields):
        append_event(directory, kind, case, step, **fields)

    def drive(side, command):
        result = subprocess.run([str(SCRIPTS/"drive.sh"), side, json.dumps(command)], env=env,
                                capture_output=True, text=True, timeout=45)
        if result.returncode:
            raise RuntimeError(result.stderr.strip() or f"The {side} runner is unavailable.")
        response = json.loads(result.stdout)
        if not response.get("ok"):
            if response.get("message") == "element not found":
                raise ActionUnavailable(f"{side.title()} could not find the control for {command['action']}.")
            if response.get("message") in ("element is off screen", "element not revealed"):
                raise ActionUnavailable(f"{side.title()} could not scroll the control for {command['action']} onto the screen. It was not used.")
            raise RuntimeError(f"Could not perform {command['action']} on {side}: {response.get('message','No response')}")
        return response

    directory.mkdir(parents=True, exist_ok=True)
    (directory/"events.jsonl").touch(exist_ok=False)
    emit("run", title=plan["title"], pid=str(os.getpid()))
    for case in selected:
        emit("plan", case, title=plan["cases"][case]["title"])
    # Use the same device lock as the worked example and other workbench instances.
    lock = simulator_lock.path()
    owned = False
    current, step_id = selected[0], ""
    results = {}
    interrupted = False

    def record(status, detail):
        emit("result", current, step_id, status=status, detail=detail)
        results[current] = (status, detail)

    try:
        owned = subprocess.run(["shlock", "-p", str(os.getpid()), "-f", str(lock)]).returncode == 0
        if not owned:
            raise RuntimeError("Another run is using the simulators.")
        emit("observed", detail="Connecting the selected simulator drivers")
        selected_devices, variables = driver_env(plan, directory, workspace)
        env = dict(os.environ, **variables)
        prepare = subprocess.run([str(driver_connection())], env=env, stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, text=True, timeout=900)
        print(prepare.stdout, flush=True)
        if prepare.returncode:
            raise RuntimeError(next(iter(reversed(prepare.stdout.strip().splitlines())), "Driver preparation failed."))
        for current in selected:
            case = plan["cases"][current]
            step_id = ""
            emit("case", current)
            review = []
            for step in case["steps"]:
                step_id = step["id"]
                emit("step", current, step_id, action=step["action"], expected=step["expected"])
                mismatch = None
                blocked = bool(step.get("setup"))
                inconclusive = False
                fallback = None
                reuse = False
                readiness = step.get("readiness")
                if readiness:
                    try:
                        reuse, detail = setup_readiness(step, current, env, drive,
                                                       lambda text: emit("observed",current,step_id,detail=text))
                        emit("observed", current, step_id, detail=("Prerequisite satisfied. " if reuse else "Preparing the missing prerequisite. ") + detail)
                    except ObservationUnavailable as error:
                        mismatch, blocked = str(error), True
                cursors = {}
                if not mismatch:
                    try:
                        cursors = outcome_cursors(step,current,env)
                    except ObservationUnavailable as error:
                        mismatch, blocked = str(error), True
                if not mismatch and not reuse and step.get("procedure"):
                    procedure = subprocess.run([sys.executable, pack_script(env, "step.py"), step["procedure"], current, step_id],
                                               env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=300)
                    print(procedure.stdout, flush=True)
                    if procedure.returncode:
                        mismatch = next(iter(reversed(procedure.stdout.strip().splitlines())), "The procedure could not finish.")
                        if procedure.returncode == 3:
                            # The screenshot path uses the same unresponsive XCTest connection.
                            raise RuntimeError(mismatch)
                        blocked = blocked or procedure.returncode != 1
                try:
                    for command in ([] if reuse or mismatch else step.get("commands", [])):
                        drive(command["on"], {k:v for k,v in command.items() if k != "on"})
                except ActionUnavailable as error:
                    mismatch, blocked = str(error), True
                if readiness and "probe" in readiness and not reuse and not mismatch:
                    try:
                        observation = probe_readiness(readiness, current, step_id, env)
                        if observation["state"] == "ready":
                            emit("observed", current, step_id, detail=observation["detail"])
                        else:
                            mismatch, blocked = observation["detail"], True
                    except ObservationUnavailable as error:
                        mismatch, blocked = str(error), True
                checks = [] if mismatch or (reuse and "missingLayouts" in readiness) else step.get("checks", [])
                for index, check in enumerate(checks):
                    try:
                        if "probe" in check:
                            matched, detail = observe_outcome(check,current,step_id,env,cursors.get(index))
                        else:
                            selector = check.get("screen") or next(check[k] for k in ("identifier","label","contains") if k in check)
                            matched = check_step(check, drive)
                            detail = (f"{check['on'].title()} · Accessibility · ‘{selector}’ was {'visible' if check.get('exists', True) else 'absent'}."
                                      if matched else f"{check['on'].title()} did not show the expected state for ‘{selector}’ within {check.get('within',10)}s.")
                    except ObservationUnavailable as error:
                        mismatch = str(error)
                        fallback = check if check.get("visualFallback") else None
                        inconclusive = not blocked and ("probe" in check or bool(fallback))
                        blocked = not inconclusive
                        break
                    if not matched:
                        mismatch = detail
                        break
                    emit("observed", current, step_id, detail=detail)
                captures = list(step.get("capture", []))
                if fallback and fallback["on"] not in captures:
                    captures.append(fallback["on"])
                # Record where each device stopped, so a failed step shows the screen it could not handle.
                if mismatch:
                    captures.extend(side for side in selected_devices if side not in captures)
                for side in captures:
                    image = f"{current}+{step_id}+{side}.png"
                    try:
                        subprocess.run([str(SCRIPTS/"shot.sh"), side, str(directory/image)], env=env, check=True, timeout=15)
                        emit("image", current, step_id, side=side, file=image)
                        if fallback and side == fallback["on"]:
                            mismatch += " Visual review: " + fallback["visualFallback"]
                    except (OSError, subprocess.SubprocessError):
                        note = f"{side.title()} screenshot unavailable."
                        emit("observed", current, step_id, detail=note)
                        if fallback and side == fallback["on"]:
                            mismatch += " " + note
                        elif step.get("review"):
                            review.append(note)
                if mismatch:
                    record("BLOCKED" if blocked else ("UNVERIFIED" if inconclusive else "FAIL"), mismatch)
                    break
                if step.get("review"):
                    review.append(step["review"])
            else:
                record("UNVERIFIED" if review else "PASS", " ".join(review) if review else "All declared checks matched.")
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as error:
        interrupted = True
        if current not in results:
            record("BLOCKED", str(error))
    finally:
        for current in selected:
            if current not in results:
                step_id = ""
                record("NOT_RUN", "The run stopped before this case started.")
        lines = [f"# {plan['title']}", "", "| Case | Verdict | Evidence |", "| --- | --- | --- |"]
        lines.extend(f"| {case} | {status} | {detail.replace('|', ' / ')} |" for case,(status,detail) in results.items())
        (directory/"report.md").write_text("\n".join(lines)+"\n")
        emit("end", detail="Interrupted" if interrupted else "Completed")
        if owned:
            lock.unlink(missing_ok=True)
    return int(any(v[0] in {"BLOCKED","FAIL","NOT_RUN"} for v in results.values()))


def main():
    workspace = workspaces.from_environment()
    plan = json.loads(workspace.catalog.read_text(encoding="utf-8"))
    validate(plan)
    validate_pack(plan, workspace)
    eligible = [k for k,v in plan["cases"].items() if runnable(v)]
    if sys.argv[1:] == ["--list"]:
        for key in eligible:
            print(key, plan["cases"][key]["title"])
        return 0
    if sys.argv[1:2] == ["env"] and len(sys.argv) == 3:
        # Shell exports for driving the simulators outside a run, such as from the side chat.
        _, variables = driver_env(plan, sys.argv[2], workspace)
        variables.update(E2E_CONNECT=str(driver_connection()), E2E_LOCK=str(simulator_lock.path()))
        print("\n".join(f"export {key}={shlex.quote(value)}" for key, value in variables.items()))
        return 0
    selected = sys.argv[1:]
    if not selected or len(set(selected)) != len(selected) or any(key not in eligible for key in selected):
        sys.exit("Select explicitly from --list.")
    if not os.environ.get("RUN_DIR"):
        sys.exit("Start runs from the page or with `companion run`, which create the run folder.")
    return execute(plan, selected, Path(os.environ["RUN_DIR"]), workspace)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except ValueError as error:
        sys.exit(str(error))
