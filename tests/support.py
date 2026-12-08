"""Shared test setup: every engine root points into one temporary folder before any engine import."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import uuid

SANDBOX = Path(tempfile.mkdtemp(prefix="companion-tests-"))
for variable, name in (("COMPANION_DATA", "data"), ("COMPANION_STATE", "state"), ("COMPANION_CACHE", "cache")):
    os.environ[variable] = str(SANDBOX/name)
# Unit tests use fake simctl output; never boot real simulators while they run.
os.environ["COMPANION_BOOT_SIMULATORS"] = "0"
ROOT = Path(__file__).resolve().parents[1]
TESTS = Path(__file__).resolve().parent
sys.path[:0] = [str(ROOT/"engine"), str(ROOT/"engine"/"chat"), str(ROOT/"engine"/"viewer")]

FAKE_AGENT = [sys.executable, str(TESTS/"fake_agent.py"), "{prompt}"]
FAKE_READ_ONLY_AGENT = [sys.executable, str(TESTS/"fake_read_only_agent.py"), "{prompt}"]
CATALOG = {
    "title": "Example",
    "targets": {"phone": "com.example.app"},
    "cases": {
        "A1": {
            "group": "Example", "title": "Open settings", "precondition": "Signed in.", "action": "Open settings.",
            "expected": "Settings show.", "source": "Spec 1.2", "basis": "confirmed", "method": "simulator",
            "steps": [{"id": "open", "action": "Tap Settings", "expected": "Settings show",
                       "commands": [{"on": "phone", "action": "tap", "label": "Settings"}],
                       "checks": [{"on": "phone", "exists": True, "label": "Settings"}]}],
        },
    },
}


def git(directory, *args):
    return subprocess.run(["git", "-C", str(directory), *args], capture_output=True, text=True, check=True).stdout


def repository():
    directory = Path(tempfile.mkdtemp(dir=SANDBOX, prefix="repo-"))
    git(directory, "init", "-q")
    (directory/"README.md").write_text("project\n")
    git(directory, "add", "-A")
    git(directory, "-c", "user.name=test", "-c", "user.email=test@example.com", "commit", "-qm", "init")
    return directory


def workspace(catalog=CATALOG, session=None, project=None):
    """A new workspace with the fake agent as its side chat; returns (Workspace, session ID, project)."""
    from workspace import Workspace
    import paths
    session = session or "sess_" + uuid.uuid4().hex[:12]
    project = project or repository()
    directory = paths.WORKSPACES/("ws-" + uuid.uuid4().hex[:8])
    (directory/"context").mkdir(parents=True)
    (directory/"runs").mkdir()
    config = dict(title="Example", project=str(project),
                  chat=dict(agent="fake", command=FAKE_AGENT, mode="operate", operateConfirmed=True),
                  main=dict(agent="fake", session=session))
    (directory/"companion.json").write_text(json.dumps(config))
    (directory/"catalog.json").write_text(json.dumps(catalog))
    (directory/"context"/"main-session.md").write_text("# Brief\nTesting.\n")
    return Workspace(directory), session, project


def wait_for(predicate, seconds=20):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError("Timed out waiting.")
