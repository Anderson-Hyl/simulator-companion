"""The one lock that decides who may drive the simulators: a run or the side chat.

It is machine-wide rather than per workspace, because two workspaces usually share a simulator pair.
"""
import os

import paths


def path():
    paths.STATE.mkdir(parents=True, exist_ok=True)
    return paths.STATE/"drivers.lock"


def owner():
    """The PID holding the lock while that process is alive, otherwise None."""
    try:
        pid = int(path().read_text().strip())
        if pid <= 0:
            return None
        os.kill(pid, 0)
    except (FileNotFoundError, ProcessLookupError, ValueError):
        return None
    except PermissionError:
        pass  # The process exists but belongs to another user.
    return pid
