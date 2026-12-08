"""Turn-scoped Ask proposals. Only the page's confirmed actions can publish one."""
from contextlib import contextmanager
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import unicodedata
import uuid

import handoff
import paths
import sandbox

IDENTIFIER = re.compile(r"[0-9a-f]{10}")
PROPOSAL_FENCE = re.compile(r"^[ \t]*(`{3,}|~{3,})[ \t]*companion-proposals\b[^\r\n]*", re.MULTILINE)


def split(text):
    """Remove tagged fences even when malformed; keep the surrounding answer."""
    blocks, prose = [], []
    offset = 0
    while True:
        opening = PROPOSAL_FENCE.search(text, offset)
        if not opening:
            return ("".join(prose) + text[offset:]).strip(), blocks
        prose.append(text[offset:opening.start()])
        fence = opening[1]
        closing = re.compile(rf"^[ \t]*{fence[0]}{{{len(fence)},}}[ \t]*\r?$", re.MULTILINE).search(text, opening.end())
        well_formed = opening[0].strip()[len(fence):].strip() == "companion-proposals"
        blocks.append(text[opening.end():closing.start()] if closing and well_formed else None)
        offset = closing.end() if closing else len(text)


def _keys(obj, keys):
    return isinstance(obj, dict) and set(obj) == set(keys)


def _relative(path):
    if not isinstance(path, str) or any(c in path for c in "\\\0\r\n"):
        raise ValueError("Invalid proposal path.")
    parts = tuple(path.split("/"))
    if any(p in ("", ".", "..") for p in parts) or not (parts == ("catalog.json",) or
                                                          len(parts) > 1 and parts[0] == "pack"):
        raise ValueError("Use a workspace-relative catalog.json or pack/ file path.")
    return parts


def _path_key(parts):
    # Reject aliases on case-insensitive and Unicode-normalizing volumes, too.
    return tuple(unicodedata.normalize("NFC", part).casefold() for part in parts)


def _overlap(left, right):
    a, b = _path_key(left.parts), _path_key(right.parts)
    return a[:len(b)] == b or b[:len(a)] == a


def _git_root(path):
    return sandbox.git_root(next(p for p in (path, *path.parents) if p.is_dir()), read_only=True)


def overlaps_protected(workspace, candidate):
    candidate = candidate.resolve()
    protected = [paths.ROOT, workspace.pack, workspace.brief.resolve(), _git_root(candidate.parent)]
    for repo in workspace.repositories:
        protected.extend((repo, _git_root(repo)))
    return any(p and _overlap(candidate, p) for p in protected)


def _exclude(workspace, parts):
    if overlaps_protected(workspace, workspace.directory.joinpath(*parts)):
        raise ValueError(f"Proposal target {'/'.join(parts)} overlaps a protected path.")


@contextmanager
def _directory(parts, create=False, missing_conflict=False):
    """Keep operations relative to real directories, even if a pathname is swapped for a link."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open("/", flags)
    try:
        for part in parts:
            try:
                child = os.open(part, flags, dir_fd=fd)
            except FileNotFoundError:
                if missing_conflict and not create:
                    raise RuntimeError("The file changed since this proposal. Request a new proposal.") from None
                if not create:
                    raise
                try:
                    os.mkdir(part, dir_fd=fd)
                except FileExistsError:
                    pass
                child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    except OSError as error:
        if error.errno in (errno.ELOOP, errno.ENOTDIR):
            raise ValueError("Proposals cannot use symlinks or non-directory ancestors.") from error
        raise
    finally:
        os.close(fd)


def _read_file(directory, name):
    try:
        info = os.stat(name, dir_fd=directory, follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("Proposal files must be regular files, not links or directories.")
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    except FileNotFoundError:
        return None, None
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise ValueError("Proposals cannot use symlinks.") from error
        raise
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("Proposal files must be regular files.")
        return stream.read(), stat.S_IMODE(info.st_mode)


def _hash(content):
    return None if content is None else hashlib.sha256(content).hexdigest()


@contextmanager
def _staged(directory, content, mode):
    name = ".companion-" + uuid.uuid4().hex
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fchmod(stream.fileno(), mode)
            os.fsync(stream.fileno())
        yield name
    finally:
        try:
            os.unlink(name, dir_fd=directory)
        except FileNotFoundError:
            pass


def _replace(directory, name, content, mode=0o600):
    with _staged(directory, content, mode) as temporary:
        os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)


def _unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Duplicate JSON keys.")
    return obj


class Proposals:
    def __init__(self, workspace):
        self.workspace = workspace
        self.root = workspace.directory.parts[1:]

    def parse(self, blocks):
        if len(blocks) != 1 or blocks[0] is None:
            raise ValueError("Expected exactly one complete companion-proposals block.")
        try:
            data = json.loads(blocks[0], object_pairs_hook=_unique_object)
        except (ValueError, RecursionError) as error:
            raise ValueError("Invalid proposal JSON.") from error
        if not _keys(data, ("summary", "changes")) or not isinstance(data["summary"], str) or not data["summary"].strip() \
                or not isinstance(data["changes"], list) or not data["changes"]:
            raise ValueError("Proposals need a summary and a nonempty list of changes.")
        seen = set()
        for change in data["changes"]:
            if not _keys(change, ("path", "reason", "content")) or not all(isinstance(v, str) for v in change.values()) \
                    or not change["reason"].strip():
                raise ValueError("Every change needs a path, reason and complete text content.")
            parts = _relative(change["path"])
            canonical = _path_key(parts)
            if canonical in seen:
                raise ValueError("Duplicate proposal paths.")
            seen.add(canonical)
            change["content"].encode("utf-8")
            try:
                with _directory(self.root + parts[:-1]) as parent:
                    content, _ = _read_file(parent, parts[-1])
            except FileNotFoundError:
                content = None
            _exclude(self.workspace, parts)
            change.update(id=uuid.uuid4().hex[:10], baseline=_hash(content), status="pending",
                          requiresApproval=parts == ("catalog.json",))
        # Reject unpaired surrogate escapes before the proposal reaches storage or JSON responses.
        json.dumps(data, ensure_ascii=False).encode("utf-8")
        return data

    def save(self, turn, data):
        with _directory(self.root + (".chat", "proposals"), create=True) as parent:
            _replace(parent, turn + ".json", json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8") + b"\n")

    def get(self, turn):
        if not isinstance(turn, str) or not IDENTIFIER.fullmatch(turn):
            raise ValueError("Invalid proposal turn ID.")
        try:
            with _directory(self.root + (".chat", "proposals")) as parent:
                content, _ = _read_file(parent, turn + ".json")
        except FileNotFoundError:
            return None
        return json.loads(content) if content is not None else None

    def discard(self, turn):
        try:
            with _directory(self.root + (".chat", "proposals")) as parent:
                os.unlink(turn + ".json", dir_fd=parent)
        except FileNotFoundError:
            pass

    def act(self, turn, change_id, apply, catalog_confirmed=False):
        if not isinstance(change_id, str) or not IDENTIFIER.fullmatch(change_id):
            raise ValueError("Invalid proposal change ID.")
        data = self.get(turn)
        change = next((c for c in data["changes"] if c["id"] == change_id), None) if data else None
        if not change:
            raise ValueError("Unknown proposal change.")
        if change["status"] != "pending":
            raise RuntimeError("This proposal is no longer pending. Check its current status before making edits.")
        if not apply:
            change["status"] = "rejected"
            self.save(turn, data)
            return change["status"]
        parts = _relative(change["path"])
        if parts == ("catalog.json",) and catalog_confirmed is not True:
            raise ValueError("Confirm the catalog change separately before applying.")
        session = self.workspace.main.get("session")
        if not isinstance(session, str) or not session:
            raise ValueError("Bind the workspace to a main session with `companion bind` before applying.")
        handoff.outbox(session)
        _exclude(self.workspace, parts)
        parent_parts = self.root + parts[:-1]
        with _directory(parent_parts, create=change["baseline"] is None, missing_conflict=True) as parent:
            name = parts[-1]
            old, mode = _read_file(parent, name)
            if _hash(old) != change["baseline"]:
                raise RuntimeError("The file changed since this proposal. Request a new proposal.")
            content = change["content"].encode("utf-8")
            with _staged(parent, content, mode if mode is not None else 0o644) as temporary:
                with _directory(self.root + (".chat", "backups", turn), create=True) as backups:
                    _replace(backups, change_id + (".absent" if old is None else ".before"),
                             (change["path"] + " was absent\n").encode() if old is None else old)
                # Record intent before publishing so an interrupted outbox/state update cannot replay the write.
                change["status"] = "publishing"
                self.save(turn, data)
                try:
                    _exclude(self.workspace, parts)
                    with _directory(parent_parts, missing_conflict=True) as current:
                        if not os.path.samestat(os.fstat(parent), os.fstat(current)) or _read_file(current, name) != (old, mode):
                            raise RuntimeError("The file changed since this proposal. Request a new proposal.")
                        os.replace(temporary, name, src_dir_fd=parent, dst_dir_fd=current)
                except Exception:
                    change["status"] = "pending"
                    self.save(turn, data)
                    raise
        try:
            change["outbox"] = handoff.add(session, "companion-change", "Applied proposal: " + change["path"],
                                           data["summary"] + "\n\n" + change["reason"], evidence=[change["path"]],
                                           source="user", companion=self.workspace.directory)
        except (ValueError, OSError) as error:
            change["status"] = "applied-unreported"
            try:
                self.save(turn, data)
            except (ValueError, OSError):
                pass  # The already-persisted publishing state is not retryable either.
            raise OSError(f"The file was written, but the outbox item could not be recorded: {error}") from error
        change["status"] = "applied"
        try:
            self.save(turn, data)
        except (ValueError, OSError) as error:
            raise OSError(f"The file and outbox item were written, but proposal state could not be saved: {error}") from error
        return change["status"]
