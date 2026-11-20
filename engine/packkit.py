"""Helpers for a pack's probes and procedures: driving the simulators, reading screens, exit codes.

A pack is a folder with up to three scripts that the runner calls with the selected simulators in
the environment (PHONE_UDID, WATCH_UDID, PHONE_BUNDLE, WATCH_BUNDLE, RUN_DIR, DRIVER_ROOT, ...):

- probe.py <name> <case> <step>                     readiness: prints {"state": "ready|missing|conflict|pending", "detail": ...}
- probe.py <name> <case> <step> mark <side>         prints {"cursor": ...} before the step's action
- probe.py <name> <case> <step> observe <side>      reads {"cursor": ...} on stdin, prints {"state": "match|mismatch|pending", "detail": ...}
- step.py <procedure> <case> <step>                 performs a named action; see procedure() for exit codes
- prepare.sh                                         optional; runs after the drivers are ready, e.g. to start location feeds

Contract details: references/packs.md.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import time

ENGINE = Path(os.environ.get("COMPANION_ENGINE") or Path(__file__).resolve().parent)


class Blocked(Exception):
    """The action or a prerequisite could not be completed; the outcome is unknown."""


class Mismatch(Exception):
    """The app showed the wrong outcome."""


class Unproven(Exception):
    """The evidence did not settle the outcome."""


class Offline(Exception):
    """The UI driver stopped answering; the run cannot continue."""


def drive(side, action, deadline=40, **args):
    """Send one driver command and return its response; see references/driver-protocol.md.

    The keyword arguments are the command's JSON fields (including the driver's own `timeout`);
    `deadline` is how many seconds this call waits for the driver at most.
    """
    try:
        result = subprocess.run([str(ENGINE/"drive.sh"), side, json.dumps(dict(action=action, **args))],
                                text=True, capture_output=True, timeout=deadline)
    except subprocess.TimeoutExpired as error:
        raise Offline(f"The {side} UI runner timed out during {action}.") from error
    if result.returncode:
        raise Offline(result.stderr.strip() or f"The {side} driver stopped responding.")
    response = json.loads(result.stdout)
    if not response.get("ok"):
        raise Blocked(f"{side.title()} could not perform {action}: {response.get('message')}.")
    return response


def tree(side):
    """The side's accessibility tree as text. It also lists content scrolled out of view."""
    return Path(drive(side, "tree")["file"]).read_text()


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


def screen_words(image):
    """Text recognised in a screenshot, for screens whose text is missing from the accessibility tree."""
    result = subprocess.run(["/usr/bin/swift", str(ENGINE/"tools"/"read-screen.swift"), str(image)],
                            text=True, capture_output=True, timeout=20)
    if result.returncode:
        raise Blocked("Could not read the screenshot's text.")
    return json.loads(result.stdout)


def procedure(main, offline=()):
    """Run a procedure's main() and exit the way the runner reads it.

    0: done. 1: Mismatch, the case fails. 2: Blocked or any other error, the case is blocked.
    3: Offline (or one of `offline`), the driver is gone and the run stops. The last printed line is the reason.
    """
    try:
        main()
    except (Blocked, Offline, Mismatch, Unproven, OSError, subprocess.SubprocessError, ValueError, *offline) as error:
        print(error, flush=True)
        sys.exit(1 if isinstance(error, Mismatch) else 3 if isinstance(error, (Offline, *offline)) else 2)


def answer(value):
    """Print a probe's JSON answer."""
    print(json.dumps(value, ensure_ascii=False))
