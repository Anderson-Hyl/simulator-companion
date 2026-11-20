"""Where the engine keeps workspaces, packs, state and driver builds.

Nothing is written into a project under test. Every location is under the user's home and fixed,
so a process started without TMPDIR (an agent's shell, a hook) finds the same driver build and the
same lock as one started from Terminal. Tests point the three roots elsewhere with the variables.
"""
import os
from pathlib import Path

ENGINE = Path(__file__).resolve().parent
ROOT = ENGINE.parent
CLI = ROOT/"bin"/"companion"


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
