"""Paths and atomic writes shared by the installer and hooks."""
import json
import os
from pathlib import Path
import tempfile

ROOT = Path.home() / ".local/share/ronakmistry-obsidian-memory"
CONFIG = ROOT / "config.json"
RUNTIME = ROOT / "runtime"
STATE = ROOT / "state"
COLLECTIONS = {"memory": "Memory", "projects": "Projects", "sessions": "Sessions",
               "activity": "What I did"}


def read_json(path, default=None):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return default


def atomic(path, data, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
            temporary.chmod(mode)
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def write_json(path, value):
    atomic(path, (json.dumps(value, indent=2) + "\n").encode())
