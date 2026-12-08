"""Isolated external build sandboxes so test-only patches and builds never touch the host repository.

A sandbox lives under `~/Library/Caches/simulator-companion/sandboxes/<workspace>/`:
  - `source/`: an APFS Copy-on-Write (clonefile) copy of the host project, with its own standalone
    `.git` directory (never a `git worktree`, so the host `.git/worktrees` and refs stay untouched).
    When the host is a git repo, `.git/objects/info/alternates` points read-only at the host object
    store so `git rev-parse HEAD`, `git describe` and `git diff` work inside build scripts at zero cost.
  - `DerivedData/`: isolated Xcode build outputs.

Saved test-only patches live in `<workspace>/patches/*.patch`, also outside the host repository.
"""
from datetime import datetime
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess

import paths


def read_only_git_env():
    """For host-side Git metadata reads: ignore injected Git settings but keep trusted global/system config.

    Global and system config carry safe.directory entries; suppressing them makes Git refuse a shared
    checkout, which would hide that repository from the overlap guard. Trace destinations are forced to
    /dev/null so neither inherited variables nor trace2 config can write a file anywhere.
    """
    env = {name: value for name, value in paths.child_environment().items() if not name.startswith("GIT_")}
    return dict(env, GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="",
                GIT_TRACE=os.devnull, GIT_TRACE2=os.devnull,
                GIT_TRACE2_EVENT=os.devnull, GIT_TRACE2_PERF=os.devnull)


def git_root(directory, *, read_only=False):
    """Resolved top-level directory of a git repository or worktree, or None.

    Read-only discovery cannot depend on Git trusting the checkout: a shared or group-writable
    repository may be refused as dubious ownership even though the overlap guard must still see it.
    In that case, fall back to the nearest ancestor holding a .git marker.
    """
    result = subprocess.run(["git", "-C", str(directory), "rev-parse", "--show-toplevel"],
                            env=read_only_git_env() if read_only else None, capture_output=True, text=True)
    if result.returncode == 0 and result.stdout.strip():
        return Path(result.stdout.strip()).resolve()
    if not read_only:
        return None
    root = Path(directory).resolve()
    for candidate in (root, *root.parents):
        if (candidate/".git").exists():
            return candidate
    return None


def git_common_dir(directory):
    """Resolved shared `.git` directory (for both regular checkouts and git worktrees), or None."""
    result = subprocess.run(["git", "-C", str(directory), "rev-parse", "--git-common-dir"],
                            capture_output=True, text=True, env=read_only_git_env())
    if result.returncode != 0 or not result.stdout.strip():
        return None
    raw = Path(result.stdout.strip())
    return (raw if raw.is_absolute() else (Path(directory)/raw)).resolve()


def protect_repository_writes(command, repositories):
    """Deny local agent subprocess writes to the engine, configured working trees, and their Git metadata."""
    launcher = Path("/usr/bin/sandbox-exec")
    if not launcher.is_file():
        raise RuntimeError("Live agent actions need macOS sandbox-exec to protect the repositories.")
    protected = set()
    for directory in {paths.ROOT, *repositories}:
        root = git_root(directory, read_only=True) or Path(directory).resolve()
        protected.add(root)
        if (root/".git").exists():
            metadata = git_common_dir(root)
            if metadata is None:
                raise RuntimeError(f"Cannot protect shared Git metadata for {root}.")
            protected.add(metadata)
    filters = " ".join(f"(subpath {json.dumps(str(path), ensure_ascii=False)})" for path in sorted(protected))
    return [str(launcher), "-p", f"(version 1) (allow default) (deny file-write* {filters})", *command]


def snapshot_repository(repository):
    """Compare checkout and index metadata for reporting, not to attribute changes."""
    root = git_root(repository, read_only=True)
    if root is not None:
        env = read_only_git_env()

        def read_git(*args, check=True):
            return subprocess.run(["git", "-C", str(root), "-c", "core.fsmonitor=false", *args],
                                  env=env, capture_output=True, check=check, timeout=30).stdout

        # Worktree status can execute clean filters. Enumerate paths without asking Git to read file contents.
        index = read_git("ls-files", "--stage", "--full-name", "-z")
        tracked = {entry.split(b"\t", 1)[1] for entry in index.split(b"\0") if entry}
        untracked = read_git("ls-files", "--others", "--exclude-standard", "-z")
        entries = {os.fsdecode(path) for path in tracked.union(untracked.split(b"\0")) if path}
        head = read_git("rev-parse", "--verify", "HEAD", check=False).strip()
    else:
        root = repository
        entries = {str(path.relative_to(root)) for path in root.rglob("*") if path.is_file() or path.is_symlink()}
        head, index = b"", b""
    files = {}
    for rel in entries:
        try:
            info = (root/rel).lstat()
        except (FileNotFoundError, NotADirectoryError):
            continue  # A developer may be replacing the file now.
        files[rel] = info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns
    return dict(head=head, index=index, files=files)


def repository_changes(earlier, later):
    files = sorted(path for path in earlier["files"].keys() | later["files"].keys()
                   if earlier["files"].get(path) != later["files"].get(path))
    metadata_changed = earlier["head"] != later["head"] or earlier["index"] != later["index"]
    return files, metadata_changed


def root_for(workspace):
    return paths.SANDBOXES/workspace.name


def metadata_path(workspace):
    return root_for(workspace)/"sandbox.json"


def patches_dir(workspace):
    return workspace.directory/"patches"


def status(workspace):
    meta = metadata_path(workspace)
    if not meta.is_file():
        return None
    data = json.loads(meta.read_text(encoding="utf-8"))
    source = Path(data["source_root"])
    if not source.is_dir():
        return None
    return data


def _copy_entry(src, dst):
    """Clone `src` to `dst` using APFS Copy-on-Write when supported, falling back to standard copy."""
    if subprocess.run(["cp", "-cR", str(src), str(dst)], capture_output=True).returncode == 0:
        return
    if src.is_symlink():
        os.symlink(os.readlink(src), dst)
    elif src.is_dir():
        shutil.copytree(src, dst, symlinks=True)
    else:
        shutil.copy2(src, dst, follow_symlinks=False)


def _init_detached_git(source_copy, host_root):
    """Create a standalone `.git` in `source_copy` that never writes to `host_root`."""
    env = dict(os.environ, GIT_AUTHOR_NAME="companion", GIT_AUTHOR_EMAIL="companion@localhost",
               GIT_COMMITTER_NAME="companion", GIT_COMMITTER_EMAIL="companion@localhost")
    subprocess.run(["git", "-C", str(source_copy), "init", "-q"], check=True, env=env)
    common = git_common_dir(host_root) if host_root else None
    head_proc = subprocess.run(["git", "-C", str(host_root), "rev-parse", "--verify", "HEAD"],
                               capture_output=True, text=True) if host_root else None
    if common and head_proc and head_proc.returncode == 0 and (common/"objects").is_dir():
        head_sha = head_proc.stdout.strip()
        alt = source_copy/".git"/"objects"/"info"/"alternates"
        alt.parent.mkdir(parents=True, exist_ok=True)
        alt.write_text(str((common/"objects").resolve()) + "\n", encoding="utf-8")
        packed = common/"packed-refs"
        if packed.is_file():
            shutil.copy2(packed, source_copy/".git"/"packed-refs")
        if (common/"refs"/"tags").is_dir():
            shutil.copytree(common/"refs"/"tags", source_copy/".git"/"refs"/"tags", dirs_exist_ok=True)
        subprocess.run(["git", "-C", str(source_copy), "read-tree", head_sha], check=True, env=env)
        subprocess.run(["git", "-C", str(source_copy), "update-ref", "HEAD", head_sha], check=True, env=env)
        # Snapshot the exact host working tree (including any uncommitted developer WIP) as a tag so
        # `sandbox diff` and `sandbox reset` measure only test-only changes added in the sandbox.
        tree_env = dict(env, GIT_INDEX_FILE=str(source_copy/".git"/"companion-baseline.index"))
        subprocess.run(["git", "-C", str(source_copy), "add", "-A"], check=True, env=tree_env)
        tree_sha = subprocess.check_output(["git", "-C", str(source_copy), "write-tree"], text=True, env=tree_env).strip()
        commit_sha = subprocess.check_output(
            ["git", "-C", str(source_copy), "commit-tree", tree_sha, "-p", head_sha, "-m", "host-baseline"],
            text=True, env=tree_env
        ).strip()
        subprocess.run(["git", "-C", str(source_copy), "tag", "-f", "companion-baseline", commit_sha], check=True, env=env)
        (source_copy/".git"/"companion-baseline.index").unlink(missing_ok=True)
        return head_sha, commit_sha

    subprocess.run(["git", "-C", str(source_copy), "add", "-A"], check=True, env=env)
    subprocess.run(["git", "-C", str(source_copy), "commit", "-qm", "host-baseline", "--allow-empty"], check=True, env=env)
    sha = subprocess.check_output(["git", "-C", str(source_copy), "rev-parse", "HEAD"], text=True).strip()
    subprocess.run(["git", "-C", str(source_copy), "tag", "-f", "companion-baseline", sha], check=True, env=env)
    return sha, sha


def create(workspace, force=False, apply_saved=True):
    """Create or reuse an isolated build sandbox for `workspace` without touching the host repo."""
    existing = status(workspace)
    if existing and not force:
        return existing
    if not workspace.repositories:
        raise ValueError("Workspace has no project path configured.")
    project = workspace.repositories[0]
    if not project.is_dir():
        raise ValueError(f"Host project {project} does not exist.")
    host_git = git_root(project)
    copy_from = host_git or project
    subpath = project.relative_to(copy_from)

    box = root_for(workspace).resolve()
    source_copy = box/"source"
    derived = box/"DerivedData"
    if source_copy.exists():
        shutil.rmtree(source_copy)
    source_copy.mkdir(parents=True, exist_ok=True)
    derived.mkdir(parents=True, exist_ok=True)

    for entry in copy_from.iterdir():
        if entry.name == ".git":
            continue
        _copy_entry(entry, source_copy/entry.name)

    head_sha, baseline_sha = _init_detached_git(source_copy, host_git)
    project_in_sandbox = (source_copy/subpath).resolve()
    applied = []
    if apply_saved and patches_dir(workspace).is_dir():
        for patch in sorted(patches_dir(workspace).glob("*.patch")):
            apply_patch_to(source_copy, patch)
            applied.append(patch.name)

    info = dict(
        workspace=workspace.name,
        host_project=str(project),
        host_root=str(copy_from),
        source_root=str(source_copy),
        sandbox_project=str(project_in_sandbox),
        derived_data=str(derived),
        head_commit=head_sha,
        baseline_commit=baseline_sha,
        applied_patches=applied,
        created_at=datetime.now().astimezone().isoformat(timespec="seconds"),
    )
    metadata_path(workspace).write_text(json.dumps(info, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return info


def apply_patch_to(source_copy, patch_path):
    patch_file = Path(patch_path).expanduser().resolve()
    if not patch_file.is_file():
        raise ValueError(f"Patch file {patch_file} does not exist.")
    result = subprocess.run(["git", "-C", str(source_copy), "apply", "--whitespace=nowarn", str(patch_file)],
                            capture_output=True, text=True)
    if result.returncode != 0:
        raise ValueError(f"Could not apply {patch_file.name}: {result.stderr.strip()}")


def diff(workspace):
    """Diff of test-only edits made inside the sandbox relative to the host baseline."""
    info = status(workspace)
    if not info:
        raise ValueError("No sandbox exists for this workspace. Create one with `companion sandbox <ws> create`.")
    source_copy = Path(info["source_root"])
    env = dict(os.environ, GIT_INDEX_FILE=str(source_copy/".git"/"companion-diff.index"))
    try:
        subprocess.run(["git", "-C", str(source_copy), "read-tree", "companion-baseline"], check=True, env=env)
        subprocess.run(["git", "-C", str(source_copy), "add", "-N", "."], check=True, env=env)
        return subprocess.check_output(["git", "-C", str(source_copy), "diff", "companion-baseline"],
                                       text=True, env=env)
    finally:
        (source_copy/".git"/"companion-diff.index").unlink(missing_ok=True)


def save_patch(workspace, name="test-only.patch"):
    content = diff(workspace)
    if not content.strip():
        raise ValueError("The sandbox has no changes relative to the host project.")
    filename = name if name.endswith(".patch") else f"{name}.patch"
    if "/" in filename or filename.startswith("."):
        raise ValueError("Give a plain patch file name (for example `instrumentation.patch`).")
    target = patches_dir(workspace)/filename
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return target


def reset(workspace):
    info = status(workspace)
    if not info:
        raise ValueError("No sandbox exists for this workspace.")
    source_copy = Path(info["source_root"])
    head_sha = info["head_commit"]
    subprocess.run(["git", "-C", str(source_copy), "read-tree", "--reset", "-u", "companion-baseline"], check=True)
    subprocess.run(["git", "-C", str(source_copy), "clean", "-fdq"], check=True)
    subprocess.run(["git", "-C", str(source_copy), "update-ref", "HEAD", head_sha], check=True)
    subprocess.run(["git", "-C", str(source_copy), "read-tree", head_sha], check=True)


def clean(workspace):
    box = root_for(workspace)
    if box.exists():
        shutil.rmtree(box)
        return True
    return False


def exports(workspace):
    info = create(workspace, force=False)
    pairs = {
        "SANDBOX_ROOT": info["source_root"],
        "SANDBOX_PROJECT": info["sandbox_project"],
        "SANDBOX_DERIVED_DATA": info["derived_data"],
    }
    return "\n".join(f"export {k}={shlex.quote(v)}" for k, v in pairs.items())
