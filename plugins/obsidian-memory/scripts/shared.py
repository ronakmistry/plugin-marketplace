"""Paths, file locks, and atomic writes shared by the installer and hooks."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import tempfile

if os.name == "nt":
    import msvcrt
else:
    import fcntl

ROOT = Path.home() / ".local/share/ronakmistry-obsidian-memory"
CONFIG = ROOT / "config.json"
RUNTIME = ROOT / "runtime"
STATE = ROOT / "state"
COLLECTIONS = {"memory": "Memory", "projects": "Projects", "sessions": "Sessions",
               "activity": "What I did"}


def read_json(path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return default


def atomic(path, data, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        temporary.chmod(mode)
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def write_json(path, value):
    atomic(path, (json.dumps(value, indent=2) + "\n").encode())


@contextmanager
def locked(handle, shared=False, wait=True):
    if os.name == "nt":
        # Windows byte-range locks also block I/O from other handles. Lock a
        # byte beyond the end of our small text files without extending them.
        offset = 1 << 40
        fd = handle.fileno()
        position = os.lseek(fd, 0, os.SEEK_CUR)
        os.lseek(fd, offset, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_LOCK if wait else msvcrt.LK_NBLCK, 1)
        finally:
            os.lseek(fd, position, os.SEEK_SET)
        try:
            yield
        finally:
            handle.flush()
            position = os.lseek(fd, 0, os.SEEK_CUR)
            os.lseek(fd, offset, os.SEEK_SET)
            try:
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            finally:
                os.lseek(fd, position, os.SEEK_SET)
    else:
        mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
        fcntl.flock(handle, mode | (0 if wait else fcntl.LOCK_NB))
        try:
            yield
        finally:
            handle.flush()
            fcntl.flock(handle, fcntl.LOCK_UN)
