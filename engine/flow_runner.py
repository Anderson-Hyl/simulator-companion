"""Execute a workspace's catalog of cases on target simulators or macOS apps and record each step's evidence."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import select
import shlex
import signal
import subprocess
import sys
import threading
import time
import uuid

from owned_fixtures import confirm_resolution, reserve_resolution
from packkit import EXTERNAL_MARKER, EXTERNAL_PREREQUISITE_EXIT, EXTERNAL_SCOPES, FINDING_PREFIX, driver_wait_seconds
import paths
import run_summary
import scenario_builder
import simulator_lock
import targets as target_specs
import workspace as workspaces
from timeline import append_event, format_check, format_driver_command, redact_catalog_input
import covering_resolver
import simulator_boot
from screen_evidence import OVERLAY_ROLES, ObservationUnavailable, foreground_areas, layout_matches, navigation_tab, on_screen, screen_fingerprint, visible_text_excerpt

SCRIPTS = paths.ENGINE
ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
UI_ACTIONS = {"tap", "click", "doubleTap", "doubleClick", "rightClick", "longPress",
              "reveal", "swipe", "scroll", "drag", "type", "key", "crown", "orientation"}

_stop_requested = False
_in_cleanup = False
_run_directory = None
_prepare_active = False
_prepare_skipped = False
_prepare_id = None


def _begin_prepare():
    global _prepare_active, _prepare_skipped, _prepare_id
    _prepare_active, _prepare_skipped = True, False
    _prepare_id = uuid.uuid4().hex
    return _prepare_id


def _end_prepare():
    """Commit the repair result unless Skip won while it was still being assembled."""
    global _prepare_active, _prepare_id
    try:
        return workspaces.settle_repair(_run_directory, _prepare_id, "closed") == "skip"
    finally:
        _prepare_active, _prepare_id = False, None


class RunStopped(Exception):
    """Raised when the user requests stopping the current run."""


class ActionUnavailable(RuntimeError):
    pass


class SetupPrerequisiteUnavailable(ObservationUnavailable):
    """The pack reported a prerequisite the app's own UI cannot reach."""

    def __init__(self, reason, scope):
        super().__init__(reason)
        self.scope = scope


class NavigationNotHittable(ActionUnavailable):
    """The driver verified that it did not send input."""


def check_stopped():
    global _stop_requested, _prepare_skipped
    if _in_cleanup:
        return
    if _run_directory is not None and (_run_directory/workspaces.STOP_REQUEST).is_file():
        _stop_requested = True
    if _stop_requested:
        raise RunStopped("Stopped by user.")
    if _prepare_id is not None and workspaces.repair_decision(_run_directory, _prepare_id) == "skip":
        _prepare_skipped = True


def _terminate_process_group(proc):
    if proc.returncode is not None:
        return
    # start_new_session makes pid the group ID. Keep the leader unreaped until we finish signaling,
    # even if it exits on TERM before another process in the group does.
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        pass
    else:
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline:
            try:
                os.killpg(proc.pid, 0)
            except (ProcessLookupError, PermissionError):
                break  # On macOS a group containing only the zombie leader can report EPERM.
            time.sleep(0.05)
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    proc.wait()


def run_child(cmd, *, env=None, cwd=None, input_text=None, timeout=None, capture=True, merge_stderr=False, check=False, on_line=None):
    """Run a child process in its own session so stop requests cancel it immediately."""
    check_stopped()
    env = paths.child_environment(env)
    if on_line is not None and capture and input_text is None:
        if _prepare_active and _prepare_skipped:
            return subprocess.CompletedProcess(cmd, -signal.SIGTERM, "", None)
        stderr_arg = subprocess.STDOUT if merge_stderr else None
        proc = subprocess.Popen(
            cmd,
            env=env,
            cwd=cwd,
            stdin=None,
            stdout=subprocess.PIPE,
            stderr=stderr_arg,
            text=False,
            start_new_session=True,
        )
        raw_chunks = []
        buf = bytearray()
        deadline = None if timeout is None else time.monotonic() + timeout
        try:
            fd = proc.stdout.fileno()
            while True:
                check_stopped()
                if _prepare_active and _prepare_skipped:
                    _terminate_process_group(proc)
                    break
                wait_for = 0.1
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise subprocess.TimeoutExpired(
                            cmd, timeout, output=b"".join(raw_chunks).decode("utf-8", errors="replace")
                        )
                    wait_for = min(0.1, remaining)
                readable, _, _ = select.select([fd], [], [], wait_for)
                if not readable:
                    continue
                chunk = os.read(fd, 4096)
                if not chunk:
                    break
                raw_chunks.append(chunk)
                buf.extend(chunk)
                while True:
                    nl = buf.find(b"\n")
                    if nl < 0:
                        break
                    line_bytes = bytes(buf[:nl])
                    del buf[:nl + 1]
                    on_line(line_bytes.decode("utf-8", errors="replace").rstrip("\r"))
            if buf:
                on_line(bytes(buf).decode("utf-8", errors="replace").rstrip("\r"))
            while proc.returncode is None:
                check_stopped()
                if _prepare_active and _prepare_skipped:
                    _terminate_process_group(proc)
                    break
                if os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG):
                    check_stopped()
                    if _prepare_active and _prepare_skipped:
                        _terminate_process_group(proc)
                    else:
                        proc.wait()
                    break
                remaining = 0.1 if deadline is None else deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(
                        cmd, timeout, output=b"".join(raw_chunks).decode("utf-8", errors="replace")
                    )
                time.sleep(min(0.1, remaining))
        except BaseException:
            _terminate_process_group(proc)
            raise
        finally:
            proc.stdout.close()
        check_stopped()
        stdout = b"".join(raw_chunks).decode("utf-8", errors="replace")
        if check and proc.returncode != 0:
            raise subprocess.CalledProcessError(proc.returncode, cmd, output=stdout, stderr=None)
        return subprocess.CompletedProcess(cmd, proc.returncode, stdout, None)

    stdout_arg = subprocess.PIPE if capture else None
    stderr_arg = subprocess.STDOUT if (capture and merge_stderr) else (subprocess.PIPE if capture else None)
    proc = subprocess.Popen(
        cmd,
        env=env,
        cwd=cwd,
        stdin=subprocess.PIPE if input_text is not None else None,
        stdout=stdout_arg,
        stderr=stderr_arg,
        text=True,
        start_new_session=True,
    )
    deadline = None if timeout is None else time.monotonic() + timeout
    try:
        while True:
            check_stopped()
            remaining = None if deadline is None else deadline - time.monotonic()
            try:
                wait = 0.1 if remaining is None else max(0, min(0.1, remaining))
                stdout, stderr = proc.communicate(input=input_text, timeout=wait)
                break
            except subprocess.TimeoutExpired:
                input_text = None  # communicate retains pending input and partial output across retries.
                if deadline is not None and time.monotonic() >= deadline:
                    raise
    except BaseException:
        _terminate_process_group(proc)
        raise
    finally:
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()
    check_stopped()
    if check and proc.returncode != 0:
        raise subprocess.CalledProcessError(proc.returncode, cmd, output=stdout, stderr=stderr)
    return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)


_DRIVER_NOISE_PREFIXES = (
    "CompileSwift ", "SwiftCompile ", "CompileC ", "Ld ", "ProcessInfoPlistFile ",
    "Copy", "CreateBuildDirectory ", "WriteAuxiliaryFile ", "ClangStatCache ",
    "RegisterExecutionPolicyException ", "Validate ", "Touch ", "CodeSign ",
    "ProcessProductPackaging ", "MkDir ", "SymLink ", "note:", "builtin-",
    "/Applications/", "/Users/", "cd ", "export ",
)


def _driver_milestone(line):
    stripped = line.strip()
    if not stripped or line.startswith("    "):
        return None
    for prefix in _DRIVER_NOISE_PREFIXES:
        if stripped.startswith(prefix):
            return None
    if (stripped.startswith(("Running pack ", "Building UI driver", "Starting ", "Waiting for ", "Activating ", "** TEST", "** BUILD"))
            or "error:" in stripped.lower()
            or "warning:" in stripped.lower()
            or len(stripped) <= 120):
        return stripped
    return None


def _make_line_emitter(emit, case, step, *, phase="output", max_lines=50, transform=None, echo=False):
    count = 0
    last_line = None
    capped = False

    def on_line(line):
        nonlocal count, last_line, capped
        if echo:
            print(line, flush=True)
        stripped = line.strip()
        if stripped.startswith(FINDING_PREFIX):
            raw_payload = stripped[len(FINDING_PREFIX):].strip()
            try:
                payload = json.loads(raw_payload)
            except ValueError:
                payload = None
            if isinstance(payload, dict):
                behavior = str(payload.get("behavior") or "").strip()
                observed_text = str(payload.get("observed") or "").strip()
                detail = (
                    f"{behavior}: {observed_text}"
                    if (behavior and observed_text and not observed_text.startswith(behavior))
                    else (observed_text or behavior)
                )
                if detail:
                    emit("observed", case, step, detail=detail, phase="finding", finding=payload)
                    return
        text = transform(line) if transform else stripped
        if not text:
            return
        if len(text) > 200:
            text = text[:197] + "…"
        if text == last_line:
            return
        if count >= max_lines:
            if not capped:
                capped = True
                emit("observed", case, step, detail="… additional output omitted from timeline (see runner.log)", phase=phase)
            return
        last_line = text
        count += 1
        emit("observed", case, step, detail=text, phase=phase)

    return on_line


def sleep_interruptible(seconds):
    check_stopped()
    remaining = max(0.0, float(seconds))
    while remaining > 0:
        chunk = min(0.1, remaining)
        time.sleep(chunk)
        check_stopped()
        remaining -= chunk


@contextmanager
def _install_stop_handlers(directory=None):
    global _stop_requested, _run_directory
    previous_stop, _stop_requested = _stop_requested, False
    previous_directory, _run_directory = _run_directory, directory
    if threading.current_thread() is not threading.main_thread():
        try:
            yield
        finally:
            _run_directory, _stop_requested = previous_directory, previous_stop
        return
    previous_term = signal.getsignal(signal.SIGTERM)
    previous_int = signal.getsignal(signal.SIGINT)

    def _handle_stop(signum, frame):
        global _stop_requested
        _stop_requested = True

    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous_term)
        signal.signal(signal.SIGINT, previous_int)
        _run_directory, _stop_requested = previous_directory, previous_stop


def runnable(case):
    return case["method"] == "simulator" and case["basis"] in {"confirmed", "derived"} and bool(case.get("steps"))


def headless_case(case):
    return case.get("method") == "headless" and case.get("basis") in {"confirmed", "derived"}


def eligible_cases(plan, native_opt_in):
    headless = [key for key, case in plan["cases"].items() if headless_case(case)]
    if headless and not native_opt_in:
        return headless
    return [key for key, case in plan["cases"].items() if runnable(case)]


def validate_layouts(layouts, location):
    if not isinstance(layouts, list) or not layouts:
        raise ValueError(f"{location} needs at least one screen layout")
    for layout in layouts:
        if not isinstance(layout, list) or not layout:
            raise ValueError(f"{location} needs nonempty screen layouts")
        for marker in layout:
            if (not isinstance(marker, dict) or set(marker) - {"role", "label", "identifier", "title", "value"}
                    or not ({"label", "title", "identifier"} & marker.keys())
                    or not all(isinstance(v, str) and v.strip() for v in marker.values())):
                raise ValueError(f"{location} needs exact accessibility markers")


def validate_route(route, location, shared=False):
    fields = {"from", "layouts", "action", "control"} | ({"to"} if shared else set())
    if (not isinstance(route, dict) or set(route) != fields or route["action"] not in ("click", "tap")
            or any(not isinstance(route[k], str) or not route[k].strip() for k in fields & {"from", "to"})):
        raise ValueError(f"{location} needs named screens and one navigation action")
    validate_layouts(route["layouts"], location)
    control = route["control"]
    if (not isinstance(control, dict) or set(control) not in ({"label"}, {"identifier"}, {"title"})
            or not all(any(control.items() <= marker.items() for marker in layout) for layout in route["layouts"])):
        raise ValueError(f"{location} must identify the navigation control in every source layout")


def validate_covering(covering, location):
    if isinstance(covering, dict) and set(covering) == {"from", "layouts", "procedure"}:
        if (not isinstance(covering["from"], str) or not covering["from"].strip()
                or not isinstance(covering["procedure"], str) or not ID.fullmatch(covering["procedure"])):
            raise ValueError(f"{location} needs a named covering and a dismiss procedure")
        validate_layouts(covering["layouts"], location)
    else:
        validate_route(covering, location)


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
    require(isinstance(plan.get("cases"), dict) and plan["cases"], "Include at least one case")
    methods = {case.get("method") for case in plan["cases"].values()}
    raw_targets = plan.get("targets", {})
    targets = {} if raw_targets == {} and "headless" in methods and "simulator" not in methods else target_specs.parse_targets(raw_targets)
    decisions = plan.get("decisions", {})
    for key, decision in decisions.items():
        require(ID.fullmatch(key) and string(decision.get("question")), f"Invalid decision {key}")
        if decision.get("answer"):
            require(string(decision.get("source")), f"{key} needs a source for its answer")
    for case_id, case in plan["cases"].items():
        require(ID.fullmatch(case_id), f"Invalid case ID {case_id}")
        for key in ("group", "title", "precondition", "action", "expected", "source"):
            require(string(case.get(key)), f"{case_id} needs {key}")
        require(case.get("basis") in {"confirmed", "derived", "needs-decision", "observation"}, f"{case_id} needs an expectation basis")
        require(case.get("method") in {"simulator", "manual", "device", "sequence", "headless"}, f"{case_id} needs a coverage method")
        if case["basis"] == "derived":
            require(string(case.get("rationale")), f"{case_id} needs the derivation from its source")
        key = case.get("decision")
        if key or case["basis"] == "needs-decision":
            require(key in decisions, f"{case_id} needs a linked decision")
            require(bool(decisions[key].get("answer")) == (case["basis"] != "needs-decision"), f"{case_id} conflicts with the recorded decision")
        steps = case.get("steps", [])
        if case["method"] == "simulator" and case["basis"] in {"confirmed", "derived"}:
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
            if "clearCoverings" in step:
                sides = step["clearCoverings"]
                require(step.get("setup") is True and isinstance(sides, list) and sides
                        and all(isinstance(side, str) and side in targets for side in sides) and len(sides) == len(set(sides)),
                        f"{case_id}/{name} may clear coverings only on declared setup targets")
            if "keepCoverings" in step:
                require(step.get("setup") is True and type(step["keepCoverings"]) is bool,
                        f"{case_id}/{name} may keep coverings only on a setup step, as a boolean")
            if "procedure" in step:
                require(isinstance(step["procedure"], str) and ID.fullmatch(step["procedure"]) and not step.get("commands"),
                        f"{case_id}/{name} needs a named procedure that owns the UI action and its evidence")
            for cmd in step.get("commands", []):
                require(cmd.get("on") in targets and cmd.get("action") in UI_ACTIONS, f"{case_id}/{name} has an unsupported UI action")
                if cmd["action"] == "type":
                    literal = isinstance(cmd.get("text"), str) and "textEnv" not in cmd
                    env_name = cmd.get("textEnv")
                    reference = ("text" not in cmd and isinstance(env_name, str)
                                 and re.fullmatch(paths.INPUT_PREFIX + r"[A-Z0-9_]+", env_name))
                    require(literal or reference,
                            f"{case_id}/{name} type action needs textEnv naming a {paths.INPUT_PREFIX}… variable or non-secret literal text")
            for check in step.get("checks", []):
                require(check.get("on") in targets, f"{case_id}/{name} needs a declared observation target")
                if "visualFallback" in check:
                    require(string(check["visualFallback"]), f"{case_id}/{name} needs a visible fact for fallback review")
                if "probe" in check:
                    require(string(check["probe"]) and ID.fullmatch(check["probe"])
                            and set(check) <= {"on", "probe", "mode", "within", "visualFallback"}
                            and check.get("mode") in ("current", "after-action")
                            and type(check.get("within", 10)) in (int, float) and 0 < check.get("within", 10) <= 240,
                            f"{case_id}/{name} needs a named outcome probe, mode and positive observation window")
                    if check["mode"] == "after-action":
                        require(not step.get("setup") and (step.get("commands") or step.get("procedure")),
                                f"{case_id}/{name} needs an action for fresh outcome evidence")
                elif "layouts" in check:
                    layouts = check["layouts"]
                    require(string(check.get("screen")) and set(check) <= {"on", "screen", "layouts", "within", "visualFallback"},
                            f"{case_id}/{name} needs a named screen check")
                    validate_layouts(layouts, f"{case_id}/{name}")
                else:
                    require(type(check.get("exists")) is bool and "screen" not in check and
                            sum(string(check.get(k)) for k in ("identifier", "label", "contains")) == 1, f"{case_id}/{name} needs a specific visibility check")
                require(type(check.get("within", 10)) in (int, float) and 0 <= check.get("within", 10) <= 240, f"{case_id}/{name} has an invalid observation window")
            if "readiness" in step:
                rule = step["readiness"]
                require(step.get("setup") is True and isinstance(rule, dict), f"{case_id}/{name} can reuse only a setup step")
                if "probe" in rule:
                    require(string(rule["probe"]) and ID.fullmatch(rule["probe"]) and set(rule) <= {"probe", "within", "resolveConflict"}
                            and ("resolveConflict" not in rule or (string(rule["resolveConflict"]) and ID.fullmatch(rule["resolveConflict"])))
                            and type(rule.get("within", 15)) in (int, float) and 0 < rule.get("within", 15) <= 240,
                            f"{case_id}/{name} needs a named, bounded readiness probe")
                elif "routes" in rule:
                    checks = step.get("checks", [])
                    routes = rule["routes"]
                    require(set(rule) == {"routes"} and isinstance(routes, list) and 0 < len(routes) <= 16
                            and len(checks) == 1 and "layouts" in checks[0] and not step.get("commands") and not step.get("procedure"),
                            f"{case_id}/{name} needs one goal screen and up to 16 navigation routes")
                    for route in routes:
                        validate_route(route, f"{case_id}/{name}")
                else:
                    checks = step.get("checks", [])
                    require(set(rule) == {"missingLayouts"} and len(checks) == 1 and "layouts" in checks[0],
                            f"{case_id}/{name} needs one ready screen and its known missing layouts")
                    validate_layouts(rule["missingLayouts"], f"{case_id}/{name}")
            require(set(step.get("capture", [])) <= set(targets), f"{case_id}/{name} captures an undeclared target")
            if step.get("review"):
                require(step.get("capture") and string(step["review"]), f"{case_id}/{name} needs an image and a review instruction")
        teardown = case.get("teardown", [])
        require(isinstance(teardown, list), f"{case_id} needs a list of teardown steps")
        for item in teardown:
            require(runnable(case), f"{case_id} can declare teardown only for an automated case")
            name = item.get("id", "")
            require(set(item) == {"id", "action", "expected", "procedure"}
                    and ID.fullmatch(name) and name not in seen
                    and isinstance(item.get("procedure"), str) and ID.fullmatch(item["procedure"])
                    and all(string(item.get(key)) for key in ("action", "expected")),
                    f"{case_id}/{name or 'teardown'} needs a unique id, action, expectation and pack procedure")
            seen.add(name)

    for item in plan.get("coverage", []):
        require(string(item.get("change")), "Each coverage entry needs a diff path or symbol and its effect")
        ids = item.get("cases", [])
        require(isinstance(ids, list) and all(k in plan["cases"] for k in ids), "Coverage references an unknown case")
        require(ids or string(item.get("reason")), "An uncovered change needs a reason")


def simctl(*args):
    return run_child(["xcrun", "simctl", *args], check=True, timeout=30).stdout


def devices(raw_targets, configured=None):
    """Resolve each declared target side to its simulator UDID or 'host' for macOS."""
    specs = target_specs.parse_targets(raw_targets)
    return target_specs.resolve_devices(specs, configured=configured, simctl_fn=simctl)


def pack_env(workspace, run_dir):
    """Pack paths are workspace-scoped, including for target-free headless runs."""
    return dict(
        RUN_DIR=str(Path(run_dir).resolve()),
        COMPANION_ENGINE=str(SCRIPTS), COMPANION_WORKSPACE=str(workspace.directory),
        COMPANION_PACK=str(workspace.pack or ""), COMPANION_FEATURE_PACK=str(workspace.feature_pack or ""),
        PYTHONPATH=os.pathsep.join(filter(None, [str(paths.ENGINE), *map(str, workspace.pack_layers),
                                                 os.environ.get("PYTHONPATH")])),
    )


def driver_env(plan, run_dir, workspace):
    """The variables the drivers, probes and procedures need for the selected targets."""
    specs = target_specs.parse_targets(plan["targets"])
    selected = target_specs.resolve_devices(specs, configured=workspace.simulators, simctl_fn=simctl)
    # Cache identity follows destinations, not the workspace's aliases. Keep the standard phone/watch path.
    cache_parts = [selected[side] if specs[side].uses_simulator else "macos-host"
                   for side in sorted(selected, key=lambda side: specs[side].destination(selected[side]))]
    cache = paths.CACHE/"drivers"
    work = cache/"-".join(cache_parts)
    legacy = []
    if len(cache_parts) > 1:
        # Older caches concatenate the same parts in alias order. Match exact parts, including hyphens in UDIDs.
        tokens = re.compile("|".join(map(re.escape, sorted(cache_parts, key=len, reverse=True))))
        for entry in cache.iterdir() if cache.is_dir() else ():
            if entry != work and not entry.is_symlink() and entry.is_dir():
                parts = tokens.findall(entry.name)
                if "-".join(parts) == entry.name and sorted(parts) == sorted(cache_parts):
                    legacy.append(str(entry))
    lock_keys = sorted({specs[s].lock_key(selected[s] if specs[s].uses_simulator else None) for s in selected})
    target_manifest = {
        side: {
            "platform": specs[side].platform,
            "bundle": specs[side].bundle_id,
            "scheme": specs[side].driver_scheme,
            "destination": specs[side].destination(selected[side]),
            "udid": selected[side] if specs[side].uses_simulator else "",
            "usesSimulator": specs[side].uses_simulator,
        }
        for side in selected
    }
    variables = dict(
        **pack_env(workspace, run_dir),
        E2E_WORK=str(work),
        E2E_LEGACY_WORKS="\n".join(sorted(legacy)),
        DRIVER_ROOT=str(work/"control"),
        E2E_SIDES=" ".join(selected),
        E2E_LOCK_KEYS=" ".join(lock_keys),
        # Target-neutral names: the sides in catalog order, and the first declared one.
        COMPANION_SIDES=" ".join(side for side in specs if side in selected),
        COMPANION_PRIMARY_SIDE=next(side for side in specs if side in selected),
        COMPANION_TARGETS_JSON=json.dumps(target_manifest, separators=(",", ":")),
        E2E_FIXTURE_DIR=str(workspace.fixtures/work.name),
    )
    for side, device_id in selected.items():
        prefix = specs[side].env_prefix
        variables[f"{prefix}_BUNDLE"] = specs[side].bundle_id
        variables[f"{prefix}_PLATFORM"] = specs[side].platform
        if specs[side].uses_simulator:
            variables[f"{prefix}_UDID"] = device_id
    if any(isinstance(case, dict) and headless_case(case) for case in plan["cases"].values()):
        variables["COMPANION_HEADLESS_DEFAULT"] = "1"
    return selected, variables


def driver_connection():
    return SCRIPTS/"ready-drivers.sh"


def pack_script(env, name):
    """A probe or procedure script: the workspace's feature pack wins over the shared app pack.

    validate_pack checks that one of them has it before a run.
    """
    roots = [env[key] for key in ("COMPANION_FEATURE_PACK", "COMPANION_PACK") if env.get(key)]
    for root in roots:
        if (Path(root)/name).is_file():
            return str(Path(root)/name)
    return str(Path(roots[0])/name)


def validate_pack(plan, workspace, selected=None):
    """Only require the hooks the selected cases use."""
    needs = set()
    for key in plan["cases"] if selected is None else selected:
        case = plan["cases"][key]
        if headless_case(case):
            needs.add("headless.py")
        for step in case.get("steps", []):
            readiness = step.get("readiness", {})
            if step.get("procedure") or readiness.get("resolveConflict"):
                needs.add("step.py")
            if "probe" in readiness or any("probe" in check for check in step.get("checks", [])):
                needs.add("probe.py")
        if case.get("teardown"):
            needs.add("step.py")
    layers = workspace.pack_layers
    missing = sorted(name for name in needs if workspace.pack_file(name) is None)
    if missing:
        where = " and ".join(str(p) for p in layers)
        raise ValueError("The catalog requires hooks, but "
                         + (f"the workspace's packs ({where}) lack " if layers else "no pack is set, so it lacks ")
                         + ", ".join(missing) + ".")


def read_screen(side, drive):
    response = drive(side, {"action": "tree"})
    if not response.get("file"):
        raise ObservationUnavailable(f"The {side} driver returned no accessibility snapshot.")
    try:
        return Path(response["file"]).read_text()
    except (OSError, UnicodeError) as error:
        raise ObservationUnavailable(f"The {side} accessibility snapshot could not be read.") from error


def read_probe(args, env, timeout, *, payload=None):
    try:
        result = run_child([sys.executable, pack_script(env, "probe.py"), *args], env=env,
                           input_text=json.dumps(payload) if payload is not None else None, capture=True,
                           check=True, timeout=max(.01, timeout))
        observation = json.loads(result.stdout)
        if isinstance(observation, dict):
            return observation
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        raise ObservationUnavailable(f"Could not read evidence from ‘{args[0]}’.") from error
    raise ObservationUnavailable(f"Invalid evidence from ‘{args[0]}’.")


def outcome_cursors(step, case, env, emit_obs=None):
    cursors = {}
    for index, check in enumerate(step.get("checks", [])):
        if "probe" in check and check["mode"] == "after-action":
            if emit_obs:
                emit_obs(f"Marking pre-action cursor for probe ‘{check['probe']}’…")
            args = [check["probe"], case, step["id"], "mark", check["on"]]
            cursor = read_probe(args, env, check.get("within", 10), payload={}).get("cursor")
            if not ((type(cursor) is int and cursor >= 0) or (isinstance(cursor, str) and cursor.strip())):
                raise ObservationUnavailable(f"No pre-action cursor from ‘{check['probe']}’.")
            cursors[index] = cursor
    return cursors


def observe_outcome(check, case, step_id, env, cursor):
    args = [check["probe"], case, step_id, "observe", check["on"]]
    deadline = time.monotonic() + check.get("within", 10)
    source = f"{check['on'].title()} · {check['probe']} · "
    detail = "No conclusive observation within the time limit."
    while time.monotonic() < deadline:
        result = read_probe(args, env, deadline - time.monotonic(), payload={"cursor": cursor})
        state, detail = result.get("state"), result.get("detail")
        if not isinstance(detail, str) or not detail.strip():
            raise ObservationUnavailable(source + "Missing evidence detail.")
        if state in ("match", "mismatch"):
            return state == "match", source + detail
        if state != "pending":
            raise ObservationUnavailable(source + detail)
        sleep_interruptible(min(.25, max(0, deadline - time.monotonic())))
    raise ObservationUnavailable(source + detail)


def probe_readiness(rule, case, step_id, env):
    deadline = time.monotonic() + rule.get("within", 15)
    while time.monotonic() < deadline:
        observation = read_probe([rule["probe"], case, step_id], env, deadline - time.monotonic())
        if not isinstance(observation.get("detail"), str) or not observation["detail"].strip():
            raise ObservationUnavailable("The readiness probe returned no usable evidence.")
        state = observation.get("state")
        if state in ("ready", "missing", "conflict"):
            return observation
        if state != "pending":
            raise ObservationUnavailable(observation["detail"])
        sleep_interruptible(min(.5, max(0, deadline - time.monotonic())))
    raise ObservationUnavailable(f"Prerequisite ‘{rule['probe']}’ is still pending. No setup action was repeated.")


def load_navigation(packs):
    """Merge `navigation.json` from the given packs, most specific first (feature pack, then app pack).

    A page defined by an earlier pack replaces the same page of a later one; routes are concatenated in
    order, so feature routes are tried before the app's shared ones.
    """
    if packs is None:
        packs = []
    elif isinstance(packs, (str, Path)):
        packs = [packs]
    merged = {}
    for pack in reversed([Path(p) for p in packs if p]):
        path = pack/"navigation.json"
        if not path.is_file():
            continue
        navigation = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(navigation, dict):
            raise ValueError(f"{path} must map target sides to navigation maps")
        for side, spec in navigation.items():
            if not isinstance(spec, dict):
                merged[side] = spec
                continue
            current = merged.setdefault(side, {})
            if not isinstance(current, dict):
                merged[side] = current = {}
            for key, value in spec.items():
                if key == "pages" and isinstance(value, dict) and isinstance(current.get("pages"), dict):
                    current["pages"] = {**current["pages"], **value}
                elif key in {"routes", "coverings"} and isinstance(value, list) and isinstance(current.get(key), list):
                    current[key] = value + current[key]
                else:
                    current[key] = value
    return merged


def apply_pack_navigation(plan, packs):
    """Compile reusable paths to each setup goal, without changing the saved catalog or its assertions."""
    navigation = load_navigation(packs)
    for side in plan.get("targets", {}):
        spec = navigation.get(side, {})
        if not isinstance(spec, dict) or set(spec) - {"pages", "routes", "coverings"}:
            raise ValueError(f"navigation.json: invalid map for {side}")
        pages, routes, coverings = spec.get("pages", {}), spec.get("routes", []), spec.get("coverings", [])
        if not isinstance(pages, dict) or not isinstance(routes, list) or not isinstance(coverings, list):
            raise ValueError(f"navigation.json: invalid pages, routes or coverings for {side}")
        for covering in coverings:
            validate_covering(covering, f"navigation.json: {side}/coverings")
        for page, layouts in pages.items():
            validate_layouts(layouts, f"navigation.json: {side}/{page}")
        for route in routes:
            validate_route(route, f"navigation.json: {side}", shared=True)
        for case in plan["cases"].values():
            for step in case.get("steps", []):
                if side in step.get("clearCoverings", []):
                    step.setdefault("_coveringRules", {})[side] = coverings
                checks, rule = step.get("checks", []), step.get("readiness", {})
                if (not step.get("setup") or len(checks) != 1 or checks[0]["on"] != side or set(rule) - {"routes"}
                        or step.get("procedure") or step.get("commands")):
                    continue
                goal = checks[0]
                if "layouts" not in goal:
                    marker = {k: goal[k] for k in ("label", "identifier") if k in goal}
                    if not goal.get("exists") or not marker:
                        continue
                    goal = dict(goal, screen=step["id"], layouts=[[marker]])
                destination = goal["screen"]
                local = rule.get("routes", [])
                distances = {r["from"]: 1 for r in local}
                distances[destination] = 0
                # Work backwards from the goal and case-specific starting pages. Ignore unrelated routes.
                for _ in routes:
                    changed = False
                    for r in routes:
                        if r["to"] in distances and distances[r["to"]] + 1 < distances.get(r["from"], float("inf")):
                            distances[r["from"]] = distances[r["to"]] + 1
                            changed = True
                    if not changed:
                        break
                entries = [r for r in routes if r["to"] in distances and distances[r["to"]] < distances[r["from"]]]
                if entries or destination in pages or "layouts" in checks[0]:
                    step["readiness"] = dict(routes=local, entries=entries, goal=goal, page=pages.get(destination))


def _emit_obs(observed, text, phase="setup"):
    try:
        observed(text, phase=phase)
    except TypeError:
        observed(text)


def navigation_control(route, areas):
    control = dict(route["control"])
    roles = {marker.get("role") for layout in route["layouts"] if layout_matches(areas, [layout])
             for marker in layout if control.items() <= marker.items()}
    if len(roles) == 1 and None not in roles:
        control["role"] = roles.pop()
    return control


def external_prerequisite(detail):
    """Split a scoped external-prerequisite line into (scope, reason); None when it is not one.

    A procedure that exits with EXTERNAL_PREREQUISITE_EXIT without the marker is not trusted as
    external: app state a person could reach through the UI belongs to scene repair.
    """
    prefix = EXTERNAL_MARKER + "["
    if not detail.startswith(prefix) or "]" not in detail:
        return None
    scope, _, reason = detail[len(prefix):].partition("]")
    if scope not in EXTERNAL_SCOPES or not reason.strip():
        return None
    return scope, reason.strip()


def clear_coverings(side, rules, drive, dismiss, observed, *, wait=10, allow_generic=False, context=None):
    """Normalize a setup's foreground.

    Declared pack rules win. With `allow_generic`, an undeclared cover is resolved by the
    app-agnostic covering resolver, which refuses permission/destructive choices it cannot
    make safely. The resolution is learned globally under the app's bundle identifier.
    """
    attempted = set()
    previous = None
    pending = None
    deadline = time.monotonic() + wait
    context = dict(context or {})
    while True:
        check_stopped()
        snapshot = read_screen(side, drive)
        current_cover = covering_resolver.cover(snapshot)
        if pending:
            # Learn only once the evidence shows the dismissal changed the screen.
            if current_cover is None or current_cover.signature != pending.signature:
                covering_resolver.remember(pending, **context)
                pending = None
        areas = foreground_areas(snapshot)
        overlay_open = any(attrs["role"] in OVERLAY_ROLES or attrs.get("identifier") == "PopoverDismissRegion"
                           for area in areas for _, attrs in area)
        matches = [rule for rule in rules if layout_matches(areas, rule["layouts"])]
        if len(matches) > 1:
            raise ObservationUnavailable(f"{side}: ambiguous covering screen; no further input sent.")
        if not matches:
            decision = covering_resolver.decide(snapshot, **context) if allow_generic else None
            if decision and decision.is_dismiss:
                if decision.signature == previous:
                    if time.monotonic() >= deadline:
                        raise ObservationUnavailable(f"{side}: covering ‘{decision.kind}’ did not clear in time.")
                    sleep_interruptible(.25)
                    continue
                if decision.signature in attempted or time.monotonic() >= deadline:
                    raise ObservationUnavailable(f"{side}: covering ‘{decision.kind}’ is still present; no action repeated.")
                drive(side, decision.dismiss_command(snapshot))
                pending = decision
                attempted.add(decision.signature)
                previous = decision.signature
                origin = "learned" if decision.learned else "resolved"
                _emit_obs(observed, f"{side}: {origin} cover ‘{decision.kind}’ via {decision.control} ({decision.reason}); checking the foreground again.")
                deadline = time.monotonic() + wait
                continue
            if overlay_open or current_cover is not None:
                reason = f" {decision.reason}." if decision and decision.reason else ""
                raise ObservationUnavailable(f"{side}: an unrecognized overlay is still open;{reason} no dismiss action guessed.")
            if attempted:
                _emit_obs(observed, f"{side}: verified that the known coverings cleared.")
            return
        rule = matches[0]
        name = rule["from"]
        if name == previous:
            if time.monotonic() >= deadline:
                raise ObservationUnavailable(f"{side}: covering ‘{name}’ did not clear in time.")
            sleep_interruptible(.25)
            continue
        if time.monotonic() >= deadline or name in attempted:
            raise ObservationUnavailable(f"{side}: covering ‘{name}’ is still present; no action repeated.")
        if "procedure" in rule:
            dismiss(rule["procedure"], side)
        else:
            drive(side, dict(action=rule["action"], requireUniqueHittable=True, **navigation_control(rule, areas)))
        attempted.add(name)
        previous = name
        _emit_obs(observed, f"{side}: sent dismissal for ‘{name}’; checking the foreground again.")
        deadline = time.monotonic() + wait


def setup_readiness(step, case, env, drive, observed, on_no_window=None):
    rule = step["readiness"]
    if "probe" in rule:
        _emit_obs(observed, f"Checking readiness probe ‘{rule['probe']}’ (up to {rule.get('within', 15)}s)…", phase="setup")
        observation = probe_readiness(rule, case, step["id"], env)
        if observation["state"] == "conflict":
            operation = rule.get("resolveConflict")
            if not operation:
                raise ObservationUnavailable(observation["detail"] + " No transition is declared for this conflict.")
            resource = observation.get("resource")
            reserve_resolution(env["E2E_FIXTURE_DIR"], resource, operation)
            _emit_obs(observed, "Leaving the previous test scenario. " + observation["detail"], phase="setup")
            try:
                result = run_child([sys.executable, pack_script(env, "step.py"), operation, case, step["id"]],
                                   env=dict(env, E2E_CONFLICT_RESOURCE=resource), capture=True, timeout=90)
            except (OSError, subprocess.SubprocessError) as error:
                raise ObservationUnavailable("The cleanup outcome is unknown. No new setup was started.") from error
            if result.returncode:
                reason = result.stdout.strip() or result.stderr.strip() or "Cleanup did not confirm completion."
                raise ObservationUnavailable(reason.splitlines()[-1])
            observation = probe_readiness(rule, case, step["id"], env)
            if observation["state"] == "conflict":
                raise ObservationUnavailable("A conflicting scenario is still present. No new setup was started.")
            confirm_resolution(env["E2E_FIXTURE_DIR"], resource)
            _emit_obs(observed, "Verified the transition out of the previous scenario. " + observation["detail"], phase="setup")
        return observation["state"] == "ready", observation["detail"]
    check = rule.get("goal", step["checks"][0])
    if "routes" in rule:
        local = rule["routes"]
        routes = local + rule.get("entries", [])
        side = check["on"]
        used = set()
        deadline = time.monotonic() + check.get("within", 10)
        previous = None
        waiting_for = None
        _emit_obs(observed, f"Checking screen ‘{check['screen']}’ (up to {check.get('within', 10)}s)…", phase="setup")
        while True:
            check_stopped()
            try:
                areas = foreground_areas(read_screen(side, drive))
            except ObservationUnavailable as error:
                if "no readable window bounds" in str(error) and on_no_window and on_no_window(side):
                    continue
                if time.monotonic() >= deadline:
                    raise
                if waiting_for != str(error):
                    _emit_obs(observed, f"{side}: waiting for a readable foreground window; no input sent. {error}", phase="setup")
                    waiting_for = str(error)
                sleep_interruptible(.25)
                continue
            at_destination = bool(rule.get("page") and layout_matches(areas, rule["page"]))
            if (not rule.get("page") or at_destination) and layout_matches(areas, check["layouts"]):
                return True, f"Verified {check['screen']} after {len(used)} navigation action(s)."
            matches = [] if at_destination else [index for index, route in enumerate(local) if layout_matches(areas, route["layouts"])]
            if not matches and not at_destination:
                matches = [i for i in range(len(local), len(routes)) if layout_matches(areas, routes[i]["layouts"])]
            if len(matches) > 1:
                raise ObservationUnavailable(f"Ambiguous starting screen for {check['screen']}; no control was used.")
            if time.monotonic() >= deadline:
                if at_destination:
                    missing = closest_missing_markers(areas, check['layouts'])
                    raise ObservationUnavailable(f"Reached the destination page for {check['screen']}. Missing from the closest goal layout: "
                                                 f"{missing}. Verify fixture eligibility and the installed build; no further navigation was attempted.")
                reason = ("No known safe route from this foreground screen." if not matches else
                          (waiting_for or "The last navigation action did not reach the goal."))
                raise ObservationUnavailable(f"Did not reach {check['screen']}. {reason}")
            if matches:
                index = matches[0]
                route = routes[index]
                action, source = route['action'], route['from']
                control = navigation_control(route, areas)
            else:
                # A matching platform tab advertises its destination; arbitrary content buttons do not.
                control = None if at_destination else (navigation_tab(areas, {check['screen']})
                                                       or navigation_tab(areas, {r['from'] for r in routes}))
                if not control:
                    sleep_interruptible(.25)
                    continue
                index = ('tab', control.get('label') or control['title'])
                action, source = 'click', 'discovered ' + control['tabContainer']
            if index == previous:
                sleep_interruptible(.25)
                continue
            if index in used:
                raise ObservationUnavailable(f"Navigation loop on the way to {check['screen']}; stopped before repeating an action.")
            try:
                drive(side, dict(action=action, requireUniqueHittable=True, **control))
            except NavigationNotHittable as error:
                if waiting_for != str(error):
                    _emit_obs(observed, f"{side}: waiting for the navigation control to become hittable. {error}", phase="setup")
                    waiting_for = str(error)
                sleep_interruptible(.25)
                continue
            _emit_obs(observed, f"{side}: {source} → {action} {control}", phase="setup")
            waiting_for = None
            previous = index
            used.add(index)
    for attempt in range(2):
        snapshot = read_screen(check["on"], drive)
        try:
            ready = on_screen(snapshot, check["layouts"])
            missing = on_screen(snapshot, rule["missingLayouts"])
            break
        except ObservationUnavailable as error:
            if attempt == 0 and "no readable window bounds" in str(error) and on_no_window and on_no_window(check["on"]):
                continue
            raise
    if ready == missing:
        raise ObservationUnavailable(f"The current {check['on']} screen cannot establish whether ‘{check['screen']}’ is ready.")
    return ready, check["screen"] + (" is already visible." if ready else " has a recognized starting screen.")


def closest_missing_markers(areas, layouts):
    return min(([marker for marker in layout if not layout_matches([area], [[marker]])]
                for area in areas for layout in layouts), key=len)


def check_step(check, drive, on_no_window=None):
    side = check["on"]
    selector = {k: v for k, v in check.items() if k in {"identifier", "label", "contains"}}
    deadline = time.monotonic() + check.get("within", 10)
    while True:
        check_stopped()
        if "layouts" in check:
            snapshot = read_screen(side, drive)
            try:
                areas = foreground_areas(snapshot)
                matched = layout_matches(areas, check["layouts"])
            except ObservationUnavailable as error:
                if "no readable window bounds" in str(error) and on_no_window and on_no_window(side):
                    continue
                raise
        else:
            response = drive(side, dict(action="exists", timeout=0, onScreen=check["exists"], **selector))
            if response["message"] not in {"true", "false"}:
                raise RuntimeError("Invalid visibility response from the UI runner.")
            matched = (response["message"] == "true") == check["exists"]
        if matched:
            return True, ''
        if time.monotonic() >= deadline:
            detail = (f" Missing from the closest goal layout: {closest_missing_markers(areas, check['layouts'])}."
                      if 'layouts' in check else '')
            return False, detail
        sleep_interruptible(0.25)


def screenshot_sides(step, devices, mismatch):
    if mismatch:
        return list(devices)
    if "capture" in step or step.get("setup"):
        return list(step.get("capture", []))
    involved = {item["on"] for item in (*step.get("commands", []), *step.get("checks", []))}
    return [side for side in devices if not involved or side in involved]


def begin_run(directory, plan, catalog_text):
    directory.mkdir(parents=True, exist_ok=True)
    (directory/"events.jsonl").touch(exist_ok=False)
    # Publish atomically: the viewer may already be polling this directory.
    catalog = json.loads(catalog_text) if catalog_text is not None else plan
    safe_catalog = redact_catalog_input(catalog)
    tmp = directory/".catalog.snapshot.tmp"
    with tmp.open("x", encoding="utf-8") as stream:
        stream.write(catalog_text if catalog_text is not None and catalog == safe_catalog
                     else json.dumps(safe_catalog, ensure_ascii=False, indent=2))
    tmp.replace(directory/run_summary.CATALOG_SNAPSHOT)


def execute(plan, selected, directory, workspace, *, catalog_text=None, runtime_inputs=None):
    global _in_cleanup
    runtime_inputs = runtime_inputs or {}

    def emit(kind, case="", step="", **fields):
        append_event(directory, kind, case, step, **fields)

    def drive(side, command):
        wait = driver_wait_seconds(command['action'])
        is_typing = command["action"] == "type"
        if is_typing and "textEnv" in command:
            name = command["textEnv"]
            if not runtime_inputs.get(name):
                raise ActionUnavailable(f"The input environment variable {name} is not set.")
            command = {"action": "type", "text": runtime_inputs[name]}
        try:
            result = run_child([str(SCRIPTS/"drive.sh"), side, "-", str(wait)], env=env,
                               input_text=json.dumps(command), capture=True, timeout=wait + 10)
            if result.returncode:
                raise RuntimeError(f"The {side} runner did not accept input." if is_typing else
                                   result.stderr.strip() or f"The {side} runner is unavailable.")
            response = json.loads(result.stdout)
        except (ValueError, subprocess.TimeoutExpired):
            if not is_typing:
                raise
            raise RuntimeError(f"The {side} runner did not complete input.") from None
        if not response.get("ok"):
            if is_typing:
                raise ActionUnavailable(f"The {side} runner could not confirm input.")
            if command["action"] == "dismissCover":
                raise ActionUnavailable(f"{side.title()}: {response.get('message', 'could not verify covering')}. No dismissal confirmed.")
            if command.get("requireUniqueHittable"):
                selector = {k: command[k] for k in ("role", "label", "title", "identifier", "tabContainer") if k in command}
                reason = response.get('message')
                if reason == 'navigation selector matched 0 hittable controls':
                    raise NavigationNotHittable(f"{side.title()}: {reason} for {selector}.")
                raise ActionUnavailable(f"{side.title()}: {reason} for {selector}. No navigation confirmed.")
            if response.get('message') in ('element not found', 'element is off screen', 'element not revealed'):
                raise ActionUnavailable(f"{format_driver_command(side, command)}: {response['message']}. Target was not used.")
            raise RuntimeError(f"Could not perform {command['action']} on {side}: {response.get('message', 'No response')}")
        return response

    begin_run(directory, plan, catalog_text)
    total_automated = sum(1 for case_def in plan["cases"].values() if runnable(case_def))
    scope = "all" if len(selected) >= total_automated else ("single" if len(selected) == 1 else "partial")
    emit(
        "run",
        title=plan["title"],
        pid=str(os.getpid()),
        head=plan.get("head", ""),
        scope=scope,
        totalAutomated=total_automated,
        mode="native",
    )
    for case in selected:
        emit("plan", case, title=plan["cases"][case]["title"])
    # Acquire the per-target locks shared with the side chat and other workspaces.
    lock_keys = []
    owned = False
    current, step_id = selected[0], ""
    results = {}
    interrupted = False
    stopped = False
    selected_devices = {}

    def record(status, detail):
        emit("result", current, step_id, status=status, detail=detail)
        results[current] = (status, detail)

    with _install_stop_handlers(directory):
        try:
            check_stopped()
            selected_devices, variables = driver_env(plan, directory, workspace)
            target_info = json.loads(variables["COMPANION_TARGETS_JSON"])
            target_bundles = {
                side: info.get("bundle", "")
                for side, info in target_info.items()
            }
            device_names = {}
            if any(info.get("usesSimulator") for info in target_info.values()):
                try:
                    available = json.loads(simctl("list", "--json", "devices", "available")).get("devices", {})
                    for runtime, items in available.items():
                        runtime_token = runtime.rsplit(".", 1)[-1] if isinstance(runtime, str) else ""
                        if "-" in runtime_token:
                            os_name, ver = runtime_token.split("-", 1)
                            runtime_label = f"{os_name} {ver.replace('-', '.')}"
                        else:
                            runtime_label = runtime_token
                        for dev in items:
                            udid = dev.get("udid")
                            if not udid:
                                continue
                            name = dev.get("name") or dev.get("deviceTypeIdentifier", "").rsplit(".", 1)[-1].replace("-", " ")
                            device_names[udid] = f"{name} ({runtime_label})" if (name and runtime_label) else (name or runtime_label)
                except (OSError, subprocess.SubprocessError, ValueError, TypeError):
                    pass
            emit(
                "context",
                targets={
                    side: {
                        "platform": info.get("platform") or "",
                        "bundle": info.get("bundle") or "",
                        "udid": info.get("udid") or "",
                        "device": "macOS host" if not info.get("usesSimulator") else (device_names.get(info.get("udid") or "") or info.get("udid") or ""),
                    }
                    for side, info in target_info.items()
                },
            )
            lock_keys = variables["E2E_LOCK_KEYS"].split()
            owned = simulator_lock.acquire(lock_keys)
            if not owned:
                raise RuntimeError("Another run or side chat is using one of the target devices.")
            if os.environ.get("COMPANION_BOOT_SIMULATORS") != "0" and workspace.config.get("bootSimulators", True) is not False:
                emit("observed", detail="Checking the selected simulators", phase="driver")
                try:
                    simulator_boot.ensure_booted(
                        target_info,
                        emit=lambda text: emit("observed", current, step_id, detail=text, phase="driver"),
                        run_fn=lambda args, timeout: run_child(["xcrun", "simctl", *args], timeout=timeout),
                        sleep_fn=sleep_interruptible,
                    )
                except (RuntimeError, OSError, subprocess.SubprocessError, ValueError) as error:
                    raise RuntimeError(f"Could not prepare the simulators: {error}") from error
            emit("observed", detail="Connecting the selected UI drivers", phase="driver")
            env = dict(paths.child_environment(), **variables)
            prepare = run_child(
                [str(driver_connection())],
                env=env,
                capture=True,
                merge_stderr=True,
                timeout=900,
                on_line=_make_line_emitter(emit, "", "", phase="driver", max_lines=40, transform=_driver_milestone, echo=True),
            )
            if prepare.returncode:
                lines = (prepare.stdout or "").strip().splitlines()
                raise RuntimeError(lines[-1] if lines else "Driver preparation failed.")

            activated_sides = set()
            blocked_prepare_cache = {}

            def on_no_window(side):
                bundle = target_bundles.get(side)
                if side in activated_sides or not bundle:
                    return False
                activated_sides.add(side)
                try:
                    drive(side, {"action": "activate", "bundleId": bundle})
                    emit("observed", current, step_id, detail=f"{side}: activated {bundle} because no foreground window was visible.", phase="driver")
                    return True
                except (ActionUnavailable, RuntimeError) as error:
                    emit("observed", current, step_id, detail=f"{side}: could not activate {bundle}: {error}", phase="driver")
                    return False

            def run_procedure(name, *, case=None, step=None, **extra_env):
                trace_case = current if case is None else case
                trace_step = step_id if step is None else step
                step_env = dict(env, PYTHONUNBUFFERED="1", COMPANION_TRACE_DRIVE="1",
                                COMPANION_TRACE_CASE=trace_case, COMPANION_TRACE_STEP=trace_step, **extra_env)
                return run_child(
                    [sys.executable, pack_script(env, "step.py"), name, trace_case, trace_step],
                    env=step_env, capture=True, merge_stderr=True, timeout=300,
                    on_line=_make_line_emitter(emit, trace_case, trace_step, phase="output", max_lines=50, echo=True),
                )

            def run_teardown(teardown):
                """Leave the case's own scene behind, whatever the verdict was.

                Cleanup steps are declared by the catalog and must be idempotent. They cannot change
                the case's verdict, but a failure is recorded so the next case is not blamed for it.
                """
                global _in_cleanup
                if not teardown:
                    return
                resuming_cleanup, _in_cleanup = _in_cleanup, True
                try:
                    for item in teardown:
                        emit("observed", current, item["id"], detail=f"Teardown: {item['action']}", phase="cleanup")
                        result = run_procedure(item["procedure"], case=current, step=item["id"])
                        lines = (result.stdout or "").strip().splitlines()
                        detail = lines[-1] if lines else ""
                        if result.returncode:
                            emit("observed", current, item["id"], detail="Teardown failed: " +
                                 (detail or "The procedure could not finish."), phase="cleanup")
                        else:
                            emit("observed", current, item["id"], detail="Teardown complete" +
                                 (f": {detail}" if detail else "."), phase="cleanup")
                except (OSError, subprocess.SubprocessError, ValueError) as error:
                    emit("observed", current, step_id, detail=f"Teardown could not run: {error}", phase="cleanup")
                finally:
                    _in_cleanup = resuming_cleanup

            def dismiss_covering(name, side):
                if not workspace.pack_file("step.py"):
                    raise ObservationUnavailable(f"Covering procedure ‘{name}’ requires a pack step.py.")
                result = run_procedure(name, COMPANION_COVERING_SIDE=side)
                if result.returncode:
                    lines = (result.stdout or "").strip().splitlines()
                    detail = lines[-1] if lines else f"Covering procedure ‘{name}’ could not finish."
                    if result.returncode == 3:
                        raise RuntimeError(detail)
                    if result.returncode == EXTERNAL_PREREQUISITE_EXIT:
                        scoped = external_prerequisite(detail)
                        if scoped:
                            raise SetupPrerequisiteUnavailable(scoped[1], scoped[0])
                    raise ObservationUnavailable(detail)

            def run_step_once(step):
                mismatch = None
                blocked = bool(step.get("setup"))
                inconclusive = False
                external_blocker = False
                external_scope = ""
                fallback = None
                reuse = False
                activated_sides.clear()
                generic_sides = list(target_bundles) if step.get("setup") and not step.get("keepCoverings") else []
                covering_sides = list(dict.fromkeys([*step.get("clearCoverings", []), *generic_sides]))

                def covering_context(side):
                    info = target_info.get(side) or {}
                    return {"bundle": info.get("bundle") or "", "platform": info.get("platform") or ""}

                def clear_side_coverings(side):
                    if side not in target_bundles:
                        return
                    try:
                        clear_coverings(
                            side,
                            step.get("_coveringRules", {}).get(side, []),
                            drive,
                            dismiss_covering,
                            lambda text: emit("observed", current, step_id, detail=text, phase="setup"),
                            allow_generic=bool(step.get("setup") and not step.get("keepCoverings")) or side in step.get("clearCoverings", []),
                            context=covering_context(side),
                        )
                    except ObservationUnavailable as error:
                        # An app that has not produced a window yet is activated by the
                        # readiness path; that is not an unknown overlay.
                        if "no readable window bounds" not in str(error):
                            raise

                try:
                    for side in covering_sides:
                        clear_side_coverings(side)
                except (ObservationUnavailable, ActionUnavailable) as error:
                    mismatch, blocked = str(error), True
                    external_blocker = isinstance(error, SetupPrerequisiteUnavailable)
                    external_scope = getattr(error, "scope", "") if external_blocker else ""
                readiness = step.get("readiness")
                if readiness and not mismatch:
                    try:
                        reuse, detail = setup_readiness(
                            step, current, env, drive,
                            lambda text, phase="setup": emit("observed", current, step_id, detail=text, phase=phase),
                            on_no_window=on_no_window,
                        )
                        emit("observed", current, step_id, detail=("Prerequisite satisfied. " if reuse else "Preparing the missing prerequisite. ") + detail, phase="setup")
                    except (ObservationUnavailable, ActionUnavailable) as error:
                        mismatch, blocked = str(error), True
                cursors = {}
                if not mismatch:
                    try:
                        cursors = outcome_cursors(
                            step, current, env,
                            emit_obs=lambda text: emit("observed", current, step_id, detail=text, phase="check"),
                        )
                    except ObservationUnavailable as error:
                        mismatch, blocked = str(error), True
                if not mismatch and not reuse and step.get("procedure"):
                    emit("observed", current, step_id, detail=f"Running procedure ‘{step['procedure']}’…", phase="action")
                    procedure = run_procedure(
                        step["procedure"],
                        COMPANION_AUTO_COVERS="1" if step.get("setup") and not step.get("keepCoverings") else "0",
                    )
                    if procedure.returncode:
                        lines = (procedure.stdout or "").strip().splitlines()
                        detail = lines[-1] if lines else "The procedure could not finish."
                        scoped = external_prerequisite(detail) if procedure.returncode == EXTERNAL_PREREQUISITE_EXIT else None
                        mismatch = scoped[1] if scoped else detail
                        if procedure.returncode == 3:
                            raise RuntimeError(mismatch)
                        external_blocker, external_scope = (True, scoped[0]) if scoped else (False, "")
                        if procedure.returncode == 4 and not blocked:
                            inconclusive = True
                        else:
                            blocked = blocked or procedure.returncode != 1
                if not mismatch and not reuse and step.get("procedure"):
                    try:
                        for side in generic_sides:
                            clear_side_coverings(side)
                    except (ObservationUnavailable, ActionUnavailable) as error:
                        mismatch, blocked = str(error), True
                try:
                    for command in ([] if reuse or mismatch else step.get("commands", [])):
                        summary = format_driver_command(command["on"], command)
                        if summary:
                            emit("observed", current, step_id, detail=summary, phase="action")
                        drive(command["on"], {k: v for k, v in command.items() if k != "on"})
                        if command["on"] in generic_sides:
                            clear_side_coverings(command["on"])
                except (ActionUnavailable, ObservationUnavailable) as error:
                    mismatch, blocked = str(error), True
                if readiness and "probe" in readiness and not reuse and not mismatch:
                    try:
                        observation = probe_readiness(readiness, current, step_id, env)
                        if observation["state"] == "ready":
                            emit("observed", current, step_id, detail=observation["detail"], phase="setup")
                        else:
                            mismatch, blocked = observation["detail"], True
                    except ObservationUnavailable as error:
                        mismatch, blocked = str(error), True
                checks = [] if mismatch or (reuse and "missingLayouts" in readiness) else step.get("checks", [])
                for index, check in enumerate(checks):
                    try:
                        emit("observed", current, step_id, detail=f"Checking: {format_check(check)}", phase="check")
                        if "probe" in check:
                            matched, detail = observe_outcome(check, current, step_id, env, cursors.get(index))
                        else:
                            selector = check.get("screen") or next(check[k] for k in ("identifier", "label", "contains") if k in check)
                            matched, diagnostic = check_step(check, drive, on_no_window=on_no_window)
                            detail = (f"{check['on'].title()} · Accessibility · ‘{selector}’ was {'visible' if check.get('exists', True) else 'absent'}."
                                      if matched else f"{check['on'].title()} did not show the expected state for ‘{selector}’ within {check.get('within', 10)}s.{diagnostic}")
                    except ObservationUnavailable as error:
                        mismatch = str(error)
                        fallback = check if check.get("visualFallback") else None
                        inconclusive = not blocked and ("probe" in check or bool(fallback))
                        blocked = not inconclusive
                        break
                    if not matched:
                        mismatch = detail
                        break
                    emit("observed", current, step_id, detail=detail, phase="check")
                return mismatch, blocked, inconclusive, fallback, external_blocker, external_scope

            for current in selected:
                check_stopped()
                case = plan["cases"][current]
                step_id = ""
                emit("case", current)
                review = []
                try:
                    for step_index, step in enumerate(case["steps"]):
                        check_stopped()
                        step_id = step["id"]
                        emit("step", current, step_id, action=step["action"], expected=step["expected"])
                        mismatch, blocked, inconclusive, fallback, external_blocker, external_scope = run_step_once(step)
                        if external_blocker:
                            emit("observed", current, step_id, detail=f"External prerequisite ({external_scope}) unavailable; "
                                 "scene repair was not attempted.", phase="setup")
                        if mismatch and blocked and not external_blocker and (step.get("setup") or step_index == 0) and scenario_builder.is_available(workspace, env):
                            pre_trees, pre_shots, pre_tree_texts = {}, {}, {}
                            for side in selected_devices:
                                try:
                                    tree_text = read_screen(side, drive)
                                    pre_tree_texts[side] = tree_text
                                    pre_tree_path = directory / f"{current}+{step_id}+{side}.before-prepare.tree.txt"
                                    pre_tree_path.write_text(tree_text, encoding="utf-8")
                                    pre_trees[side] = pre_tree_path
                                except (ValueError, RuntimeError, OSError, subprocess.SubprocessError):
                                    pass
                                try:
                                    pre_shot_path = directory / f"{current}+{step_id}+{side}.before-prepare.png"
                                    run_child([str(SCRIPTS/"shot.sh"), side, str(pre_shot_path)], env=env, capture=True, check=True, timeout=15)
                                    pre_shots[side] = pre_shot_path
                                except (OSError, subprocess.SubprocessError, RuntimeError):
                                    pass
                            checks = step.get("checks", [])
                            screen_name = next((c["screen"] for c in checks if "screen" in c), None)
                            goal_key = ("screen", screen_name) if screen_name else ("step", case.get("precondition", ""), step_id, step.get("procedure", ""))
                            fingerprint = "|".join(
                                f"{side}:{screen_fingerprint(pre_tree_texts[side])}"
                                for side in sorted(selected_devices)
                                if side in pre_tree_texts
                            ) or "none"
                            cache_key = (goal_key, fingerprint)
                            if cache_key in blocked_prepare_cache:
                                cached_summary = blocked_prepare_cache[cache_key]
                                emit("observed", current, step_id, detail=f"Skipping duplicate scenario builder for identical screen state: {cached_summary}", phase="prepare")
                                mismatch = f"{mismatch} Scenario builder: {cached_summary}"
                            else:
                                agent_name = workspace.chat.get("agent") or "agent"
                                repair_id = _begin_prepare()
                                try:
                                    emit("observed", current, step_id, detail=f"Prerequisite not ready ({mismatch}). Invoking scenario builder ({agent_name}) to prepare the starting state…", phase="prepare",
                                         stage="agent-repair-start", repair=repair_id, agent=agent_name,
                                         timeout=int(scenario_builder.prepare_timeout(workspace, env)))
                                    prep = scenario_builder.prepare_scenario(
                                        workspace, plan, current, step, mismatch, directory, env,
                                        selected_devices, pre_trees, pre_shots,
                                        run_child=run_child,
                                        observed=lambda text: emit("observed", current, step_id, detail=text, phase="prepare"),
                                    )
                                finally:
                                    skipped = _end_prepare()
                                check_stopped()
                                if skipped:
                                    prep = dict(prep, status="skipped", summary="Agent repair skipped by the person.", actions=[])
                                emit("observed", current, step_id, detail=f"Scenario builder log: {prep['log_file']}", phase="evidence", file=prep["log_file"])
                                for action_note in prep.get("actions", []):
                                    emit("observed", current, step_id, detail=f"Scenario builder action: {action_note}", phase="prepare")
                                emit("observed", current, step_id, detail=f"Scenario builder ({prep['status']}): {prep['summary']}", phase="prepare",
                                     stage="agent-repair-end", status=prep["status"])
                                if prep["status"] == "ready":
                                    emit("observed", current, step_id, detail="Scenario builder reported ready. Re-verifying step…", phase="prepare")
                                    mismatch, blocked, inconclusive, fallback, _, _ = run_step_once(step)
                                    if mismatch and prep["summary"] not in mismatch:
                                        mismatch = f"{mismatch} (After scenario builder: {prep['summary']})"
                                else:
                                    if not skipped:
                                        blocked_prepare_cache[cache_key] = prep["summary"]
                                    mismatch = f"{mismatch} Scenario builder: {prep['summary']}"
                        if mismatch:
                            for side in selected_devices:
                                try:
                                    tree_file = f"{current}+{step_id}+{side}.tree.txt"
                                    (directory/tree_file).write_text(read_screen(side, drive), encoding="utf-8")
                                    emit("observed", current, step_id, detail=f"Foreground accessibility tree: {tree_file}", phase="evidence", file=tree_file)
                                except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as error:
                                    emit("observed", current, step_id, detail=f"{side} tree unavailable: {error}", phase="evidence")
                        for side in screenshot_sides(step, selected_devices, mismatch):
                            image = f"{current}+{step_id}+{side}.png"
                            try:
                                emit("observed", current, step_id, detail=f"{side.title()} · capture screenshot {image}", phase="driver")
                                run_child([str(SCRIPTS/"shot.sh"), side, str(directory/image)], env=env, capture=True, check=True, timeout=15)
                                emit("image", current, step_id, side=side, file=image)
                                if fallback and side == fallback["on"]:
                                    mismatch += " Visual review: " + fallback["visualFallback"]
                            except (OSError, subprocess.SubprocessError):
                                note = f"{side.title()} screenshot unavailable."
                                emit("observed", current, step_id, detail=note, phase="evidence")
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
                        if review:
                            record("UNVERIFIED", " ".join(review))
                        else:
                            obs_detail = run_summary.pass_summary_detail(
                                run_summary.load_events(directory),
                                current,
                                setup_steps={s["id"] for s in case.get("steps", []) if s.get("setup")},
                                step_id=step_id or None,
                            )
                            record("PASS", obs_detail or "All declared checks matched.")
                finally:
                    run_teardown(case.get("teardown", []))
            check_stopped()
        except RunStopped:
            stopped = True
            interrupted = True
            if current not in results:
                record("NOT_RUN", "Stopped by user.")
        except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as error:
            interrupted = True
            if current not in results:
                record("BLOCKED", str(error))
        finally:
            _in_cleanup = True
            try:
                for current in selected:
                    if current not in results:
                        step_id = ""
                        record("NOT_RUN", "The run was stopped before this case started." if stopped else "The run stopped before this case started.")
                final_state = "Stopped" if stopped else ("Interrupted" if interrupted else "Completed")
                summary = run_summary.build_summary(
                    run_summary.load_events(directory),
                    run_name=directory.name,
                    directory=directory,
                    suite=plan,
                    state=final_state,
                )
                (directory/"report.md").write_text(run_summary.render_markdown(summary), encoding="utf-8")
                emit("end", detail=final_state)
                if owned:
                    if os.environ.get('COMPANION_NATIVE_SMOKE') == '1' and 'env' in locals() and 'prepare' in locals() and not prepare.returncode:
                        for side in selected_devices:
                            if selected_devices[side] == 'host':
                                subprocess.run([str(SCRIPTS/'drive.sh'), side, '{"action":"stop"}', '4'], env=env, check=False)
                    simulator_lock.release(lock_keys)
            finally:
                _in_cleanup = False
    return int(any(v[0] in {"BLOCKED", "FAIL", "NOT_RUN"} for v in results.values()))


def execute_headless(plan, selected, directory, workspace, *, catalog_text=None):
    global _in_cleanup
    begin_run(directory, plan, catalog_text)
    total_headless = sum(1 for case_def in plan["cases"].values() if headless_case(case_def))
    scope = "all" if len(selected) >= total_headless else ("single" if len(selected) == 1 else "partial")
    append_event(
        directory,
        "run",
        title=plan["title"],
        pid=str(os.getpid()),
        head=plan.get("head", ""),
        scope=scope,
        totalAutomated=total_headless,
        mode="headless",
    )
    for key in selected:
        append_event(directory, "plan", key, title=plan["cases"][key]["title"])
    successful = True
    stopped = False
    results = {}

    def emit(kind, case="", step="", **fields):
        append_event(directory, kind, case, step, **fields)

    with _install_stop_handlers(directory):
        try:
            for key in selected:
                check_stopped()
                emit("case", key)
                emit("observed", key, detail=f"Running headless case ‘{key}’…", phase="action")
                screenshot = directory/f"{key}+headless.png"
                env = dict(
                    os.environ,
                    PYTHONUNBUFFERED="1",
                    **pack_env(workspace, directory),
                    COMPANION_SCREENSHOT_PATH=str(screenshot),
                )
                try:
                    result = run_child(
                        [sys.executable, str(workspace.pack_file("headless.py")), key, str(directory)],
                        cwd=directory,
                        capture=True,
                        merge_stderr=True,
                        timeout=180,
                        env=env,
                        on_line=_make_line_emitter(emit, key, "", phase="output", max_lines=50, echo=True),
                    )
                    status = {0: "PASS", 1: "FAIL", 3: "UNVERIFIED"}.get(result.returncode, "BLOCKED")
                    detail = f"Pack runner exited with {result.returncode}. See runner.log."
                except (OSError, subprocess.TimeoutExpired) as error:
                    status, detail = "BLOCKED", str(error)
                try:
                    if screenshot.is_symlink() or not screenshot.is_file():
                        raise ValueError("not provided")
                    with screenshot.open("rb") as stream:
                        if stream.read(8) != b"\x89PNG\r\n\x1a\n":
                            raise ValueError("not a PNG")
                        stream.seek(-12, os.SEEK_END)
                        if stream.read(12) != b"\0\0\0\0IEND\xaeB`\x82":
                            raise ValueError("incomplete PNG")
                    emit("image", key, side="headless", file=screenshot.name)
                except (OSError, ValueError) as error:
                    image_detail = f"No rendered-surface screenshot ({error})."
                    emit("observed", key, detail=image_detail, phase="evidence")
                if status == "PASS":
                    obs_detail = run_summary.pass_summary_detail(run_summary.load_events(directory), key)
                    if obs_detail:
                        detail = obs_detail
                successful &= status == "PASS"
                results[key] = (status, detail)
                emit("result", key, status=status, detail=detail)
        except RunStopped:
            stopped = True
            successful = False
        finally:
            _in_cleanup = True
            try:
                for key in selected:
                    if key not in results:
                        detail = "The run was stopped before this case finished." if stopped else "The run stopped before this case started."
                        append_event(directory, "result", key, status="NOT_RUN", detail=detail)
                final_state = "Stopped" if stopped else "Completed"
                summary = run_summary.build_summary(
                    run_summary.load_events(directory),
                    run_name=directory.name,
                    directory=directory,
                    suite=plan,
                    state=final_state,
                )
                (directory/"report.md").write_text(run_summary.render_markdown(summary), encoding="utf-8")
                append_event(directory, "end", detail=final_state)
            finally:
                _in_cleanup = False
    return int(not successful)


def main():
    runtime_inputs = paths.take_runtime_inputs()
    workspace = workspaces.from_environment()
    catalog_text = workspace.catalog.read_text(encoding="utf-8")
    plan = json.loads(catalog_text)
    if sys.argv[1:2] == ["env"] and len(sys.argv) == 3:
        # Exploring a screen comes before writing the first case: only the targets must be valid.
        target_specs.parse_targets(plan.get("targets"))
        if not isinstance(plan.get("cases"), dict):
            plan["cases"] = {}
        _, variables = driver_env(plan, sys.argv[2], workspace)
        first_key = (variables.get("E2E_LOCK_KEYS") or "default").split()[0]
        variables.update(E2E_CONNECT=str(driver_connection()), E2E_LOCK=str(simulator_lock.path(first_key)))
        print("\n".join(f"export {key}={shlex.quote(value)}" for key, value in variables.items()))
        return 0
    validate(plan)
    eligible = eligible_cases(plan, os.environ.get("COMPANION_NATIVE_SMOKE") == "1")
    validate_pack(plan, workspace, eligible)
    if any(runnable(plan["cases"][key]) for key in eligible):
        apply_pack_navigation(plan, workspace.pack_layers)
    if sys.argv[1:] == ["--list"]:
        for key in eligible:
            print(key, plan["cases"][key]["title"])
        return 0
    selected = sys.argv[1:]
    if not selected or len(set(selected)) != len(selected) or any(key not in eligible for key in selected):
        sys.exit("Select explicitly from --list.")
    if not os.environ.get("RUN_DIR"):
        sys.exit("Start runs from the page or with `companion run`, which create the run folder.")
    directory = Path(os.environ["RUN_DIR"]).resolve()
    if headless_case(plan["cases"][selected[0]]):
        return execute_headless(plan, selected, directory, workspace, catalog_text=catalog_text)
    return execute(plan, selected, directory, workspace, catalog_text=catalog_text, runtime_inputs=runtime_inputs)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except ValueError as error:
        sys.exit(str(error))
