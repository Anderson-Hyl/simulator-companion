"""Per-target locks that serialize UI driving between runs and the side chat.

Each simulator UDID gets its own lock (`sim-<udid>.lock`) and native macOS UI driving gets
`macos-ui.lock`, so unrelated targets (e.g. a macOS app and an iOS simulator, or two separate
simulators) do not block each other while shared targets remain strictly mutually exclusive.
"""
import json
import os
import re
import subprocess

import paths
import targets as target_specs

SAFE_KEY = re.compile(r"[^A-Za-z0-9_.-]+")


def path(key="default"):
    """Path to one named lock file."""
    paths.LOCKS.mkdir(parents=True, exist_ok=True)
    clean = SAFE_KEY.sub("-", str(key)).strip("-") or "default"
    return paths.LOCKS/f"{clean}.lock"


def _pid_alive(pid):
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def file_owner(lock_file):
    """The live PID holding `lock_file`, or None."""
    try:
        pid = int(lock_file.read_text().strip())
    except (FileNotFoundError, ValueError, OSError):
        return None
    return pid if _pid_alive(pid) else None


def owner(keys=None):
    """First live PID holding any of `keys` (or any lock when `keys` is None), else None."""
    if keys is None:
        if not paths.LOCKS.is_dir():
            return None
        files = sorted(paths.LOCKS.glob("*.lock"))
    else:
        files = [path(k) for k in sorted(set(keys))]
    for lock_file in files:
        holder = file_owner(lock_file)
        if holder is not None:
            return holder
    return None


def acquire(keys, pid=None):
    """Atomically acquire all `keys` in sorted order with `shlock`. Releases partial locks on conflict."""
    pid_str = str(os.getpid() if pid is None else pid)
    ordered = sorted(set(keys or ["default"]))
    acquired = []
    for key in ordered:
        lock_file = path(key)
        existing = file_owner(lock_file)
        if existing is not None and str(existing) == pid_str:
            continue
        if subprocess.run(["shlock", "-p", pid_str, "-f", str(lock_file)]).returncode != 0:
            for taken in acquired:
                release_file(taken, pid_str)
            return False
        acquired.append(lock_file)
    return True


def release_file(lock_file, pid=None):
    try:
        recorded = lock_file.read_text().strip()
    except OSError:
        return
    if pid is None or recorded == str(pid) or not _pid_alive(int(recorded) if recorded.isdigit() else -1):
        lock_file.unlink(missing_ok=True)


def release_owned(lock_file, pids):
    """Release only a turn's locks, while its unreaped leader PIDs still prevent reclamation."""
    if file_owner(lock_file) in pids:
        lock_file.unlink(missing_ok=True)


def release(keys, pid=None):
    for key in sorted(set(keys or ["default"])):
        release_file(path(key), pid)


def keys_for_workspace(workspace, resolved_devices=None):
    """Lock keys for a workspace's targets without invoking simctl."""
    try:
        raw = json.loads(workspace.catalog.read_text(encoding="utf-8")).get("targets") or {}
        specs = target_specs.parse_targets(raw)
    except (OSError, ValueError):
        specs = {}
    if not specs:
        return [f"workspace-{workspace.name}"]
    configured = resolved_devices or workspace.simulators
    keys = []
    for side, spec in specs.items():
        udid = os.environ.get(f"{spec.env_prefix}_UDID") or configured.get(side)
        keys.append(spec.lock_key(udid if spec.uses_simulator else None))
    return sorted(set(keys))
