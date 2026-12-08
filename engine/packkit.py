"""Helpers for a pack's probes and procedures: driving the targets, reading screens, exit codes.

A pack is a folder with up to three scripts that the runner calls with the selected targets in the
environment. Prefer the target-neutral names and the helpers below (`sides`, `primary_side`,
`bundle`, `udid`, `activate`); per-side variables such as PHONE_UDID / WATCH_BUNDLE remain for
compatibility:

- COMPANION_SIDES, COMPANION_PRIMARY_SIDE, COMPANION_TARGETS_JSON   target-neutral
- <SIDE>_BUNDLE, <SIDE>_PLATFORM, <SIDE>_UDID                       per side (e.g. PHONE_UDID, MAC_BUNDLE)
- RUN_DIR, DRIVER_ROOT, COMPANION_PACK, COMPANION_FEATURE_PACK, ...

- probe.py <name> <case> <step>                     readiness: prints {"state": "ready|missing|conflict|pending", "detail": ...}
- probe.py <name> <case> <step> mark <side>         prints {"cursor": ...} before the step's action
- probe.py <name> <case> <step> observe <side>      reads {"cursor": ...} on stdin, prints {"state": "match|mismatch|pending", "detail": ...}
- step.py <procedure> <case> <step>                 performs a named action; see procedure() for exit codes
- prepare.sh                                         optional; runs after the drivers are ready, e.g. to start location feeds

A workspace's feature pack (`<workspace>/pack/`) is searched before the shared app pack; its step.py
can extend the app's procedures with `app_pack_module("step").PROCEDURES`.

Contract details: references/packs.md.
"""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import time

ENGINE = Path(os.environ.get("COMPANION_ENGINE") or Path(__file__).resolve().parent)
FINDING_PREFIX = "COMPANION_FINDING:"
FINDING_STATUSES = {"pass", "fail", "unverified", "blocked", "info"}
EXTERNAL_PREREQUISITE_EXIT = 5
# Only a prerequisite the app's own UI cannot reach may skip scene repair. A pack must say which kind
# it is; anything else that exits 5 is treated as an app-side scene conflict and repaired.
EXTERNAL_SCOPES = ("hardware", "credentials", "permissions", "host", "fixture")
EXTERNAL_MARKER = "COMPANION_EXTERNAL"


class Blocked(Exception):
    """The action or a prerequisite could not be completed; the outcome is unknown."""


class ExternalPrerequisite(Blocked):
    """A prerequisite outside the app's own UI needs operator intervention.

    `scope` states what is missing: hardware controls or posture (`hardware`), a login or test
    account (`credentials`), a system permission (`permissions`), host tooling (`host`), or a
    disposable data fixture the case must not create destructively (`fixture`). App state that a
    person could reach through the UI is not an external prerequisite: raise Blocked so the
    runner can construct the scene instead.
    """

    def __init__(self, reason, scope="hardware"):
        if scope not in EXTERNAL_SCOPES:
            raise ValueError(f"Unsupported external scope {scope!r}; expected one of {list(EXTERNAL_SCOPES)}.")
        self.reason = str(reason)
        self.scope = scope
        super().__init__(f"{EXTERNAL_MARKER}[{scope}] {self.reason}")


class Mismatch(Exception):
    """The app showed the wrong outcome."""


class Unproven(Exception):
    """The evidence did not settle the outcome."""


class Offline(Exception):
    """The UI driver stopped answering; the run cannot continue."""


def driver_wait_seconds(action):
    # XCTest can wait ~60s for animation quiescence before input, and again after it.
    if action in {'tap', 'click', 'doubleTap', 'doubleClick', 'rightClick', 'longPress', 'reveal',
                  'swipe', 'drag', 'scroll', 'key', 'type', 'crown', 'dismissCover'}:
        return 150
    return 30


COVER_TRIGGERS = {"tap", "click", "doubleTap", "doubleClick", "longPress", "swipe", "drag", "key", "type", "crown"}


def _raw_drive(side, action, deadline=None, **args):
    wait = driver_wait_seconds(action) if deadline is None else max(1, int(deadline) - 1)
    try:
        result = subprocess.run([str(ENGINE/"drive.sh"), side, "-", str(wait)],
                                input=json.dumps(dict(action=action, **args)),
                                text=True, capture_output=True, timeout=deadline if deadline is not None else wait + 10)
    except subprocess.TimeoutExpired as error:
        raise Offline(f"The {side} UI runner timed out during {action}.") from error
    if result.returncode:
        raise Offline(result.stderr.strip() or f"The {side} driver stopped responding.")
    response = json.loads(result.stdout)
    if not response.get("ok"):
        raise Blocked(f"{side.title()} could not perform {action}: {response.get('message')}.")
    return response


def _covering_context(side):
    info = targets().get(side) or {}
    return {"bundle": info.get("bundle") or "", "platform": info.get("platform") or ""}


def _clear_covers(side):
    """Dismiss a safe cover that appeared during a setup procedure.

    The engine opts in with COMPANION_AUTO_COVERS=1 for setup steps; normal steps keep
    their declared behavior. The resolver refuses permission and destructive choices.
    """
    if os.environ.get("COMPANION_AUTO_COVERS") != "1":
        return
    from covering_resolver import cover, decide, remember
    pending = None
    for _ in range(2):
        try:
            snapshot = Path(_raw_drive(side, "tree", deadline=30)["file"]).read_text()
            visible = cover(snapshot)
        except (Blocked, Offline, OSError, ValueError, KeyError, TypeError):
            return
        if pending:
            if visible is not None and visible.signature == pending.signature:
                return
            remember(pending, **_covering_context(side))
            pending = None
        try:
            decision = decide(snapshot, **_covering_context(side))
        except (ValueError, TypeError):
            return
        if decision is None or not decision.is_dismiss:
            return
        command = decision.dismiss_command(snapshot)
        _raw_drive(side, command.pop("action"), **command)
        pending = decision
        origin = "learned" if decision.learned else "resolved"
        print(f"Auto-dismissed {origin} cover via {decision.control}: {decision.reason}")


def drive(side, action, deadline=None, **args):
    """Send one driver command and return its response; see references/driver-protocol.md.

    The keyword arguments are the command's JSON fields (including the driver's own `timeout`);
    `deadline` is how many seconds this call waits for the driver at most. During a setup
    procedure the engine may also auto-dismiss a safe cover that the action opened.
    """
    response = _raw_drive(side, action, deadline=deadline, **args)
    if action in COVER_TRIGGERS:
        _clear_covers(side)
    return response


def tree(side):
    """The side's accessibility tree as text. It also lists content scrolled out of view."""
    return Path(drive(side, "tree")["file"]).read_text()


def targets():
    """The resolved targets: {side: {"platform", "bundle", "udid", "usesSimulator", ...}}."""
    return json.loads(os.environ.get("COMPANION_TARGETS_JSON") or "{}")


def sides():
    """The selected sides in catalog order."""
    listed = os.environ.get("COMPANION_SIDES") or os.environ.get("E2E_SIDES") or ""
    return listed.split() or list(targets())


def primary_side():
    """The first declared side: the app most procedures act on."""
    side = os.environ.get("COMPANION_PRIMARY_SIDE") or next(iter(sides()), None)
    if not side:
        raise Blocked("No target is selected.")
    return side


def target(side=None):
    side = side or primary_side()
    info = targets().get(side)
    if info is None:
        raise Blocked(f"No target named {side}; selected: {', '.join(sides()) or 'none'}.")
    return dict(info, side=side)


def bundle(side=None):
    """The app bundle ID of `side` (default: the primary side)."""
    return target(side)["bundle"]


def udid(side=None):
    """The simulator UDID of `side`; empty for a macOS target."""
    return target(side).get("udid") or ""


def activate(side=None):
    """Bring the side's app to the foreground."""
    side = side or primary_side()
    return drive(side, "activate", bundleId=bundle(side))


def app_pack_module(name):
    """Load the shared app pack's `<name>.py` (for example "step"), so a feature pack can extend it."""
    root = os.environ.get("COMPANION_PACK")
    path = Path(root)/f"{name}.py" if root else None
    if not path or not path.is_file():
        raise Blocked(f"The app pack has no {name}.py" + (f" ({root})." if root else "; companion.json names no pack."))
    spec = importlib.util.spec_from_file_location(f"companion_app_pack_{name}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def has(snapshot, label):
    return f"label: '{label}'" in snapshot or f"identifier: '{label}'" in snapshot


def until(predicate, seconds, error, interval=0.6):
    """The predicate's first truthy value within the time limit, else raise the given error."""
    deadline = time.monotonic() + seconds
    while True:
        value = predicate()
        if value:
            return value
        if time.monotonic() >= deadline:
            raise error
        time.sleep(interval)


def screen_words(image, languages=None):
    """Text recognised in a screenshot, for screens whose text is missing from the accessibility tree."""
    env = dict(os.environ)
    if languages:
        env["SCREEN_TEXT_LANGUAGES"] = ",".join(languages)
    result = subprocess.run(["/usr/bin/swift", str(ENGINE/"tools"/"read-screen.swift"), str(image)],
                            env=env, text=True, capture_output=True, timeout=20)
    if result.returncode:
        raise Blocked("Could not read the screenshot's text.")
    return json.loads(result.stdout)


def finding(status, observed, *, behavior="", expected="", evidence=""):
    """Emit one structured verification finding line for the runner timeline and report."""
    normalized = str(status or "info").lower()
    if normalized not in FINDING_STATUSES:
        raise ValueError(f"Unsupported finding status {status!r}; expected one of {sorted(FINDING_STATUSES)}.")
    payload = {
        "status": normalized,
        "observed": str(observed or "").strip(),
    }
    if behavior:
        payload["behavior"] = str(behavior).strip()
    if expected:
        payload["expected"] = str(expected).strip()
    if evidence:
        payload["evidence"] = str(evidence).strip()
    print(f"{FINDING_PREFIX}{json.dumps(payload, ensure_ascii=False)}", flush=True)


def procedure(main, offline=()):
    """Run a procedure's main() and exit the way the runner reads it.

    0: done. 1: Mismatch, the case fails. 2: Blocked or any other error, the case is blocked.
    3: Offline (or one of `offline`), the driver is gone and the run stops.
    4: Unproven, evidence is inconclusive and the case needs human review (UNVERIFIED).
    5: ExternalPrerequisite with its scope; blocked without trying scene repair. The runner
       accepts this only for the scopes in EXTERNAL_SCOPES.
    The last printed line is the reason.
    """
    try:
        main()
    except (Blocked, Offline, Mismatch, Unproven, OSError, subprocess.SubprocessError, ValueError, *offline) as error:
        print(error, flush=True)
        if isinstance(error, Mismatch):
            code = 1
        elif isinstance(error, (Offline, *offline)):
            code = 3
        elif isinstance(error, Unproven):
            code = 4
        elif isinstance(error, ExternalPrerequisite):
            code = EXTERNAL_PREREQUISITE_EXIT
        else:
            code = 2
        sys.exit(code)


def answer(value):
    """Print a probe's JSON answer."""
    print(json.dumps(value, ensure_ascii=False))
