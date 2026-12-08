"""No-follow access to the side chat's workspace-owned state."""
from contextlib import contextmanager
import errno
import os
from pathlib import Path
import stat
import uuid


@contextmanager
def directory(path, create=False):
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open("/", flags)
    try:
        for name in path.parts[1:]:
            try:
                child = os.open(name, flags, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    os.mkdir(name, mode=0o700, dir_fd=fd)
                except FileExistsError:
                    pass
                child = os.open(name, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    except OSError as error:
        if error.errno in (errno.ELOOP, errno.ENOTDIR):
            raise ValueError("Chat storage must use workspace directories, not links or files.") from error
        raise
    finally:
        os.close(fd)


def regular_file(parent, name, mode, exclusive=False):
    flags = {"rb": os.O_RDONLY, "ab+": os.O_RDWR | os.O_APPEND | os.O_CREAT,
             "wb": os.O_WRONLY | os.O_CREAT}[mode]
    if exclusive:
        flags |= os.O_EXCL
    try:
        fd = os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=parent)
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise ValueError(f"Chat storage cannot use a linked {name}.") from error
        raise
    stream = os.fdopen(fd, mode)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError(f"Chat storage requires an unlinked regular file for {name}.")
        if mode == "wb":
            stream.truncate(0)
        return stream
    except BaseException:
        stream.close()
        raise


def new_turn(parent, name):
    os.mkdir(name, mode=0o700, dir_fd=parent)
    return os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY, dir_fd=parent)


def read_text(parent, name):
    with regular_file(parent, name, "rb") as stream:
        return stream.read().decode("utf-8", errors="replace")


def write_text(parent, name, text):
    stage = ".chat-" + uuid.uuid4().hex
    try:
        with regular_file(parent, stage, "wb", exclusive=True) as stream:
            stream.write(text.encode("utf-8"))
        os.replace(stage, name, src_dir_fd=parent, dst_dir_fd=parent)
    finally:
        try:
            os.unlink(stage, dir_fd=parent)
        except FileNotFoundError:
            pass
