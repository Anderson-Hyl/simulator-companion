"""One feature or bug under test: its cases, brief, runs and side chat, kept outside the project.

A workspace is a directory with `companion.json`:

  {
    "title": "Checkout redesign · TICKET-123",
    "project": "/path/to/repository",          # read by the side chat, never written
    "repositories": ["/path/to/repository"],    # optional; defaults to [project]
    "pack": "my-app",                           # optional; a name under the packs folder or a path
    "simulators": {"phone": "<udid>", "watch": "<udid>"},   # optional; env PHONE_UDID/WATCH_UDID win
    "bootSimulators": true,                     # optional; false requires a manual boot
    "chat": {"agent": "kiro-cli", "command": ["kiro-cli", "chat", "--no-interactive", "{prompt}"]},
    "main": {"agent": "kiro-cli", "session": "<main session ID>"}
  }
"""
from datetime import datetime
import json
import os
from pathlib import Path
import re
import tempfile

import paths

CONFIG = "companion.json"
RUN_STAMP = re.compile(r"(\d{8}-\d{6})")


RUNNER_LOCK = ".runner.lock"
STOP_REQUEST = ".stop-requested"


def repair_decision(directory, repair_id):
    try:
        return (directory/f".repair-{repair_id}.decision").read_text(encoding="utf-8")
    except FileNotFoundError:
        return None


def settle_repair(directory, repair_id, decision):
    """Publish Skip or completion atomically; the first decision owns the outcome."""
    with tempfile.NamedTemporaryFile(mode="w", dir=directory, prefix=".repair-decision-") as source:
        source.write(decision)
        source.flush()
        try:
            os.link(source.name, directory/f".repair-{repair_id}.decision")
        except FileExistsError:
            return repair_decision(directory, repair_id)
    return decision


def run_started(path):
    """A run folder's start time: from its name, which the runner stamps, else from the file system.

    The name wins because copying a workspace resets the folders' creation times.
    """
    match = RUN_STAMP.match(path.name)
    if match:
        return datetime.strptime(match.group(1), "%Y%m%d-%H%M%S").timestamp()
    stat = path.stat()
    return getattr(stat, "st_birthtime", stat.st_ctime)


class Workspace:
    def __init__(self, directory):
        self.directory = Path(directory).resolve()
        self.config_path = self.directory/CONFIG
        if not self.config_path.is_file():
            raise ValueError(f"{self.directory} is not a companion workspace: {CONFIG} is missing.")
        self.config = json.loads(self.config_path.read_text(encoding="utf-8"))

    @property
    def name(self):
        return self.directory.name

    @property
    def title(self):
        return self.config.get("title") or self.name

    @property
    def catalog(self):
        return self.directory/"catalog.json"

    @property
    def runs(self):
        return self.directory/"runs"

    @property
    def brief(self):
        return self.directory/self.config.get("brief", "context/main-session.md")

    @property
    def chat_directory(self):
        return self.directory/".chat"

    @property
    def fixtures(self):
        return self.directory/".fixtures"

    @property
    def pack(self):
        """The shared app pack named in companion.json (`pack`), or None."""
        name = self.config.get("pack")
        if not name:
            return None
        path = Path(os.path.expanduser(name))
        return (path if path.is_absolute() else paths.PACKS/name).resolve()

    @property
    def feature_pack(self):
        """The workspace's own feature pack (`<workspace>/pack/`), layered over the app pack, or None."""
        path = (self.directory/"pack").resolve()
        # Existing workspaces can explicitly bind this directory as their only app pack.
        return path if path.is_dir() and path != self.pack else None

    @property
    def pack_layers(self):
        """Packs to search, most specific first: the feature pack, then the shared app pack."""
        return [p for p in (self.feature_pack, self.pack) if p]

    def pack_file(self, name):
        """The first pack layer's `name` file, or None."""
        return next((p/name for p in self.pack_layers if (p/name).is_file()), None)

    @property
    def repositories(self):
        listed = self.config.get("repositories") or ([self.config["project"]] if self.config.get("project") else [])
        return [Path(os.path.expanduser(p)).resolve() for p in listed]

    @property
    def simulators(self):
        return dict(self.config.get("simulators") or {})

    @property
    def chat(self):
        return self.config.get("chat") or {}

    @property
    def main(self):
        return self.config.get("main") or {}

    def save(self):
        with tempfile.NamedTemporaryFile("w", dir=self.directory, prefix=".companion-", delete=False, encoding="utf-8") as stream:
            json.dump(self.config, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        os.replace(stream.name, self.config_path)


def resolve(reference):
    """A workspace by path, or by name under the workspaces folder."""
    candidate = Path(os.path.expanduser(str(reference)))
    if (candidate/CONFIG).is_file():
        return Workspace(candidate)
    named = paths.WORKSPACES/str(reference)
    if "/" not in str(reference) and (named/CONFIG).is_file():
        return Workspace(named)
    raise ValueError(f"No workspace {reference}. List them with `companion workspaces`.")


def from_environment():
    directory = os.environ.get("COMPANION_WORKSPACE")
    if not directory:
        raise ValueError("Set COMPANION_WORKSPACE to the workspace directory.")
    return Workspace(directory)


def all_workspaces():
    if not paths.WORKSPACES.is_dir():
        return []
    return [Workspace(p) for p in sorted(paths.WORKSPACES.iterdir()) if (p/CONFIG).is_file()]
