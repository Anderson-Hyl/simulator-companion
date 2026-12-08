"""Where the engine keeps workspaces, packs, state, locks, sandboxes and driver builds.

Nothing is written into a project under test. Every location is under the user's home and fixed,
so a process started without TMPDIR (an agent's shell, a hook) finds the same driver build and the
same locks as one started from Terminal. Tests point the three roots elsewhere with the variables.
"""
import os
from pathlib import Path
import sys

ENGINE = Path(__file__).resolve().parent
ROOT = ENGINE.parent
CLI = ROOT/"bin"/"companion"
PYTHON_REQUIREMENT = "Use Python 3.13 or newer with os.waitid on PATH (for example, Homebrew Python)."
INPUT_PREFIX = "COMPANION_INPUT_"


def take_runtime_inputs():
    """Keep catalog input in the launcher/runner rather than their inherited environment."""
    return {name: os.environ.pop(name) for name in list(os.environ) if name.startswith(INPUT_PREFIX)}


def child_environment(environment=None):
    source = os.environ if environment is None else environment
    return {name: value for name, value in source.items() if not name.startswith(INPUT_PREFIX)}


def runtime_supported():
    return sys.version_info >= (3, 13) and hasattr(os, "waitid")


def _root(variable, xdg, fallback):
    explicit = os.environ.get(variable)
    if explicit:
        return Path(explicit)
    base = os.environ.get(xdg) if xdg else None
    return (Path(base) if base else Path.home()/fallback)/"simulator-companion"


DATA = _root("COMPANION_DATA", "XDG_DATA_HOME", ".local/share")
STATE = _root("COMPANION_STATE", "XDG_STATE_HOME", ".local/state")
CACHE = _root("COMPANION_CACHE", None, "Library/Caches")
WORKSPACES = DATA/"workspaces"
PACKS = DATA/"packs"
OUTBOX = STATE/"handoff"
LOCKS = STATE/"locks"
SANDBOXES = CACHE/"sandboxes"
