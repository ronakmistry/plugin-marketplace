"""Set up, inspect, repair, and disable local Obsidian Memory."""
import argparse
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from urllib.error import URLError
from urllib.parse import quote, urlencode
from urllib.request import urlopen

import inventory
from shared import CONFIG, ROOT, RUNTIME, STATE, COLLECTIONS, atomic, locked, read_json, write_json

HOME = Path.home()
WINDOWS = os.name == "nt"
if WINDOWS:
    import windows_schedule

LABEL = "local.ronakmistry.obsidian-memory"
PLIST = HOME / "Library/LaunchAgents" / f"{LABEL}.plist"
DOMAIN = None if WINDOWS else f"gui/{os.getuid()}"
QMD_VERSION = "2.9.0"
CADENCES = ("daily", "weekly", "monthly")
EVENTS = ("SessionStart", "UserPromptSubmit", "Stop")
PYTHON = str(Path(sys.executable).absolute())
SOURCES = Path(__file__).resolve().parent
BREW = os.environ.get("OBSIDIAN_MEMORY_BREW")
LEGACY_JOBS = ("local.obsidian-memory.daily", "local.obsidian-memory.ollama")


def run(*args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def brew():
    binary = BREW or shutil.which("brew")
    if not binary:
        raise ValueError("Homebrew is required. Run the setup bootstrap.")
    return binary


def formula(name, binary):
    package = brew()
    present = subprocess.run([package, "list", "--versions", name], stdout=subprocess.DEVNULL)
    if present.returncode:
        run(package, "install", name)
    prefix = run(package, "--prefix", name, capture_output=True, text=True).stdout.strip()
    path = Path(prefix) / "bin" / binary
    if not path.is_file():
        raise ValueError(f"Expected {binary} at {path}")
    return str(path)


def hook_file(host):
    if host == "codex":
        return (Path(os.environ.get("CODEX_HOME", HOME / ".codex")) / "hooks.json").resolve()
    return (Path(os.environ.get("CLAUDE_CONFIG_DIR", HOME / ".claude")) / "settings.json").resolve()


def legacy_handler(handler):
    command = handler.get("command", "")
    if WINDOWS:
        return re.search(r'''(?:^|[\\/\s'"])obsidian-memory\.py(?:$|[\s'"])''',
                         command, re.IGNORECASE) is not None
    try:
        return any(Path(word).name == "obsidian-memory.py" for word in
                   shlex.split(command))
    except ValueError:
        return False


def managed_handler(handler):
    command = handler.get("command", "")
    if WINDOWS:
        script = powershell_literal(RUNTIME / "hook.py")
        return any(command.startswith("& '") and command.endswith(f" {script} {host}")
                   for host in ("codex", "claude"))
    try:
        return str(RUNTIME / "hook.py") in shlex.split(command)
    except ValueError:
        return False


def powershell_literal(value):
    return "'" + str(value).replace("'", "''") + "'"


def hook_command(host):
    script = RUNTIME / "hook.py"
    if WINDOWS:
        return f"& {powershell_literal(PYTHON)} {powershell_literal(script)} {host}"
    return shlex.join([PYTHON, str(script), host])


def hook_config(path, host, enabled, replace_legacy=False):
    original = read_json(path, {})
    if not isinstance(original, dict) or not isinstance(original.get("hooks", {}), dict):
        raise ValueError(f"Invalid hook configuration in {path}")
    hooks = original.get("hooks", {})
    legacy = False
    updated = {}
    for event, groups in hooks.items():
        if not isinstance(groups, list):
            raise ValueError(f"Invalid {event} hook groups in {path}")
        kept = []
        for group in groups:
            handlers = group.get("hooks", [])
            legacy |= any(legacy_handler(handler) for handler in handlers)
            remaining = [handler for handler in handlers if not managed_handler(handler)
                         and not (replace_legacy and legacy_handler(handler))]
            if remaining or not handlers:
                kept.append({**group, "hooks": remaining} if remaining != handlers else group)
        if kept:
            updated[event] = kept
    if enabled:
        if legacy and not replace_legacy:
            raise ValueError(f"Found standalone Obsidian hooks in {path}. Confirm the switch first.")
        handler = {"type": "command", "command": hook_command(host), "timeout": 5}
        if WINDOWS and host == "claude":
            handler["shell"] = "powershell"
        for event in EVENTS:
            updated.setdefault(event, []).append({"hooks": [handler]})
    return {**original, "hooks": updated}, legacy


def save_hooks(changes):
    originals = {}
    try:
        for path, value in changes.items():
            if value == read_json(path, {}):
                continue
            if not path.exists() and not value.get("hooks"):
                continue
            previous = path.read_bytes() if path.exists() else None
            mode = path.stat().st_mode & 0o777 if previous is not None else 0o600
            if previous is not None:
                backup = ROOT / "backups" / datetime.now().strftime("%Y%m%d-%H%M%S-%f")
                atomic(backup / f"{path.parent.name}-{path.name}", previous)
            originals[path] = previous, mode
            atomic(path, (json_text(value)).encode(), mode)
    except OSError:
        for path, (previous, mode) in originals.items():
            if previous is None:
                path.unlink(missing_ok=True)
            else:
                atomic(path, previous, mode)
        raise


def json_text(value):
    return json.dumps(value, indent=2) + "\n"


def copy_runtime():
    for path in SOURCES.glob("*.py"):
        destination = RUNTIME / path.name
        if path != destination:
            atomic(destination, path.read_bytes(), 0o700)


def launcher():
    if WINDOWS:
        return f"& {powershell_literal(PYTHON)} {powershell_literal(RUNTIME / 'memoryctl.py')}"
    command = HOME / ".local/bin/ronak-obsidian-memory"
    data = ("#!/bin/sh\nexec " + shlex.join([PYTHON, str(RUNTIME / "memoryctl.py")]) + ' "$@"\n').encode()
    if command.exists() and command.read_bytes() != data:
        if str(RUNTIME / "memoryctl.py").encode() not in command.read_bytes():
            raise ValueError(f"Launcher already exists at {command}")
    atomic(command, data, 0o700)
    return shlex.quote(str(command))


def qmd_env(index):
    return {**os.environ, "PATH": index["path"], "QMD_CONFIG_DIR": str(index["config"]),
            "INDEX_PATH": str(index["db"]), "XDG_CACHE_HOME": str(index.get("cache", ROOT / "cache"))}


def qmd_run(index, *args, **kwargs):
    return run(index["binary"], "--index", "obsidian-memory", *args, env=qmd_env(index), **kwargs)


def vault_state(vault):
    return STATE / "indexes" / hashlib.sha256(os.fsencode(vault)).hexdigest()[:24]


def init_qmd(vault):
    npm = formula("node@24", "npm")
    sqlite = formula("sqlite", "sqlite3")
    prefix = ROOT / "qmd"
    binary = prefix / "node_modules/.bin/qmd"
    path = os.pathsep.join((str(Path(npm).parent), str(Path(sqlite).parent), os.defpath))
    installed = read_json(prefix / "node_modules/@tobilu/qmd/package.json", {})
    if installed.get("version") != QMD_VERSION:
        run(npm, "install", "--save-exact", "--prefix", str(prefix), f"@tobilu/qmd@{QMD_VERSION}",
            env={**os.environ, "PATH": path})
    index = vault_state(vault)
    config = index / "config"
    config.mkdir(parents=True, exist_ok=True)
    settings = {"binary": str(binary), "config": str(config), "db": str(index / "index.sqlite"),
                "path": path}
    # JSON strings are valid YAML scalars and handle user-selected paths without shell parsing.
    lines = ["collections:"]
    for name, folder in COLLECTIONS.items():
        lines.extend((f"  {name}:", f"    path: {json_text(str(vault / folder)).strip()}",
                      '    pattern: "**/*.md"'))
    atomic(config / "obsidian-memory.yml", ("\n".join(lines) + "\n").encode())
    refresh(settings)
    return settings


def refresh(index):
    import sqlite3
    source = Path(index["db"])
    with exclusive(source.with_suffix(".lock")):
        qmd_run(index, "update")
        with tempfile.TemporaryDirectory(dir=source.parent) as temporary:
            snapshot = Path(temporary) / "snapshot.sqlite"
            with sqlite3.connect(source.as_uri() + "?mode=ro", uri=True) as original:
                with sqlite3.connect(snapshot) as copy:
                    original.backup(copy)
            snapshot.replace(source.with_name("snapshot.sqlite"))


def search(config, query, collection):
    if not config.get("index"):
        search_markdown(config, query, collection)
        return
    index = config["index"]
    snapshot = Path(index["db"]).with_name("snapshot.sqlite")
    try:
        with tempfile.TemporaryDirectory(prefix="obsidian-search-") as temporary:
            directory = Path(temporary)
            db = directory / "index.sqlite"
            shutil.copyfile(snapshot, db)
            shutil.copyfile(Path(index["config"]) / "obsidian-memory.yml",
                            directory / "obsidian-memory.yml")
            local = {**index, "config": str(directory), "db": str(db), "cache": str(directory / "cache")}
            source_dir = Path(config["vault"]) / COLLECTIONS[collection]
            updated = snapshot.stat().st_mtime_ns
            if any(path.stat().st_mtime_ns > updated for path in source_dir.rglob("*.md")):
                qmd_run(local, "update", stdout=subprocess.DEVNULL)
            qmd_run(local, "search", query, "-c", collection)
    except (OSError, subprocess.SubprocessError):
        print("QMD search failed. Searching the Markdown files directly.", file=sys.stderr)
        search_markdown(config, query, collection)


def search_markdown(config, query, collection):
    directory = Path(config["vault"]) / COLLECTIONS[collection]
    for note in sorted(directory.rglob("*.md")):
        for number, line in enumerate(note.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            if query.casefold() in line.casefold():
                print(f"{note}:{number}: {line[:240]}")


@contextmanager
def exclusive(path, wait=True):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as handle, locked(handle, wait=wait):
        yield


def check_vault(vault):
    if vault == HOME or vault == vault.parent:
        raise ValueError("Choose a dedicated folder for the vault.")
    for relative in COLLECTIONS.values():
        folder = vault / relative
        if (folder.is_symlink() or getattr(folder, "is_junction", lambda: False)()
                or (folder.exists() and not folder.is_dir())):
            raise ValueError(f"Expected a normal directory at {folder}")


def init_vault(vault):
    check_vault(vault)
    for folder in COLLECTIONS.values():
        (vault / folder).mkdir(parents=True, exist_ok=True)
    for relative, title in (("Memory/Profile.md", "Profile and preferences"),
                            ("Memory/Long-term.md", "Long-term memory")):
        destination = vault / relative
        if not destination.exists() and not destination.is_symlink():
            with destination.open("x") as handle:
                handle.write(f"# {title}\n")


def open_windows_vault(vault):
    appdata = Path(os.environ.get("APPDATA", HOME / "AppData/Roaming"))
    try:
        registered = read_json(appdata / "obsidian/obsidian.json", {}).get("vaults", {})
        if any(Path(entry["path"]).resolve() == vault for entry in registered.values()):
            os.startfile("obsidian://open?" + urlencode({"path": str(vault)}, quote_via=quote))
            return
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        pass
    print(f"In Obsidian, choose Open folder as vault and select {vault}.")


def setup(args):
    vault = args.vault.expanduser().resolve()
    previous = read_json(CONFIG, {})
    if previous.get("summary") and previous["vault"] != str(vault):
        raise ValueError("Disable the current summary job before changing vaults.")
    check_vault(vault)
    hosts = sorted(set(args.host))
    selected = {host: hook_file(host) for host in hosts}
    if len(set(selected.values())) != len(selected):
        raise ValueError("The selected hosts must use separate settings files.")
    changes = {}
    legacy = False
    for host, path in selected.items():
        changes[path], detected = hook_config(path, host, True, args.switch_legacy)
        legacy |= detected
    for host, raw_path in previous.get("hook_files", {}).items():
        path = Path(raw_path)
        if path not in changes:
            changes[path], _ = hook_config(path, host, False)
    if not WINDOWS and not any((folder / "Obsidian.app").is_dir()
                               for folder in (Path("/Applications"), HOME / "Applications")):
        run(brew(), "install", "--cask", "obsidian")
    init_vault(vault)
    index = None if WINDOWS else init_qmd(vault)
    copy_runtime()
    command = launcher()
    save_hooks(changes)
    if legacy and not WINDOWS:
        for label in LEGACY_JOBS:
            old_plist = HOME / "Library/LaunchAgents" / f"{label}.plist"
            if old_plist.is_file():
                backup = ROOT / "backups" / datetime.now().strftime("%Y%m%d-%H%M%S-%f")
                atomic(backup / old_plist.name, old_plist.read_bytes())
            if launchctl("print", f"{DOMAIN}/{label}").returncode == 0:
                launchctl("bootout", f"{DOMAIN}/{label}", check=True)
            old_plist.unlink(missing_ok=True)
    config = {**previous, "active": True, "vault": str(vault), "hosts": hosts,
              "hook_files": {host: str(path) for host, path in selected.items()},
              "logging": args.logging == "on", "index": index, "command": command}
    write_json(CONFIG, config)
    if WINDOWS:
        open_windows_vault(vault)
    else:
        subprocess.run(["/usr/bin/open", "-a", "Obsidian", str(vault)], check=False)
    print(f"Vault ready at {vault}. Restart the selected clients and review Codex hooks via /hooks.")
    print(f"Run {command} status to inspect the installation.")


def launchctl(*args, check=False):
    return subprocess.run(["/bin/launchctl", *args], check=check, capture_output=not check)


def remove_schedule():
    if WINDOWS:
        windows_schedule.remove()
        return
    target = f"{DOMAIN}/{LABEL}"
    if launchctl("print", target).returncode == 0:
        launchctl("bootout", target, check=True)
    PLIST.unlink(missing_ok=True)


def install_schedule(hour_minute):
    if WINDOWS:
        windows_schedule.install(PYTHON, RUNTIME / "memoryctl.py", hour_minute)
        return
    minute = int(hour_minute.split(":")[1])
    data = plistlib.dumps({
        "Label": LABEL, "ProgramArguments": [PYTHON, str(RUNTIME / "memoryctl.py"), "scheduled"],
        "RunAtLoad": True, "StartCalendarInterval": {"Minute": minute},
        "EnvironmentVariables": {"HOME": str(HOME)},
        "StandardOutPath": str(STATE / "summary.log"),
        "StandardErrorPath": str(STATE / "summary-errors.log"),
    })
    target = f"{DOMAIN}/{LABEL}"
    loaded = launchctl("print", target).returncode == 0
    old = PLIST.read_bytes() if PLIST.exists() else None
    if loaded and old == data:
        return
    if loaded:
        launchctl("bootout", target, check=True)
    try:
        atomic(PLIST, data)
        run("/usr/bin/plutil", "-lint", str(PLIST))
        launchctl("bootstrap", DOMAIN, str(PLIST), check=True)
    except (OSError, subprocess.SubprocessError):
        if old is None:
            PLIST.unlink(missing_ok=True)
        else:
            atomic(PLIST, old)
            if loaded:
                launchctl("bootstrap", DOMAIN, str(PLIST))
        raise


@contextmanager
def ollama_server(binary, download=False, models=None):
    with socket.socket() as address:
        address.bind(("127.0.0.1", 0))
        port = address.getsockname()[1]
    models = models or ROOT / "models"
    models.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "OLLAMA_HOST": f"127.0.0.1:{port}", "OLLAMA_NO_CLOUD": "1",
           "OLLAMA_MODELS": str(models), "OLLAMA_NUM_PARALLEL": "1",
           "OLLAMA_MAX_LOADED_MODELS": "1", "OLLAMA_NOPRUNE": "1",
           "OLLAMA_DEBUG_LOG_REQUESTS": "0"}
    flags = subprocess.CREATE_NO_WINDOW if WINDOWS else 0
    with subprocess.Popen([binary, "serve"], env=env, stdin=subprocess.DEVNULL,
                          stdout=subprocess.DEVNULL, stderr=sys.stderr, creationflags=flags) as server:
        try:
            for _ in range(100):
                if server.poll() is not None:
                    raise ValueError("Local Ollama stopped during startup.")
                try:
                    with urlopen(f"http://127.0.0.1:{port}/api/version", timeout=1):
                        break
                except (URLError, TimeoutError):
                    time.sleep(0.1)
            else:
                raise ValueError("Local Ollama did not start.")
            if download:
                run(binary, "pull", inventory.MODEL, env=env)
            yield port
        finally:
            if server.poll() is None:
                server.terminate()
                try:
                    server.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    server.kill()


def ollama_binary():
    if not WINDOWS:
        return formula("ollama", "ollama")
    local_apps = Path(os.environ.get("LOCALAPPDATA", HOME / "AppData/Local"))
    candidates = [shutil.which("ollama.exe"), local_apps / "Programs/Ollama/ollama.exe"]
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return str(Path(candidate).resolve())
    raise ValueError("Install Ollama for Windows first (winget install --id Ollama.Ollama --exact).")


def preview():
    binary = ollama_binary()
    with ollama_server(binary, download=True) as port:
        sample = inventory.preview(port)
    print(sample)
    write_json(STATE / "preview.json", {"ollama": binary, "model": inventory.MODEL})


def enable_summary(config, args):
    ready = read_json(STATE / "preview.json", {})
    if not ready.get("ollama") or ready.get("model") != inventory.MODEL:
        raise ValueError("Run summary-preview and review its sample before enabling summaries.")
    summary = {"cadences": sorted(set(args.cadence)), "time": args.time, "ollama": ready["ollama"]}
    write_json(CONFIG, {**config, "summary": summary})
    try:
        install_schedule(args.time)
    except (OSError, subprocess.SubprocessError):
        write_json(CONFIG, config)
        raise
    print(f"Summaries scheduled at {args.time} local time: {', '.join(summary['cadences'])}.")


def scheduled(config):
    summary = config.get("summary")
    now = datetime.now().astimezone()
    if not config.get("active") or not summary or now.strftime("%H:%M") < summary["time"]:
        return
    vault = Path(config["vault"])
    index = config.get("index")
    state = Path(index["db"]).parent if index else vault_state(vault)
    marker = state / "summary-success.json"
    completed = [now.date().isoformat(), summary["time"], summary["cadences"]]
    if read_json(marker) == completed:
        return
    days = {day: records for day, records in inventory.read_days(vault).items() if day < now.date()}
    complete = True
    try:
        if days:
            with ollama_server(summary["ollama"]) as port:
                complete = inventory.publish(days, vault / "What I did", state / "summaries", port,
                                             summary["cadences"], now.date(), inventory.note_names(vault))
    finally:
        if index:
            refresh(index)  # Search stays current even when a summary fails.
    if not complete:
        raise ValueError("Some summaries failed. The next hourly run retries them.")
    write_json(marker, completed)


def schedule_time(value):
    if not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", value):
        raise argparse.ArgumentTypeError("Enter a local time in 24-hour HH:MM format.")
    return value


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("plan")
    configure = commands.add_parser("setup")
    configure.add_argument("--vault", type=Path, default=HOME / "Documents/Obsidian Memory")
    configure.add_argument("--host", action="append", choices=("claude", "codex"), required=True)
    configure.add_argument("--logging", choices=("on", "off"), required=True)
    configure.add_argument("--switch-legacy", action="store_true")
    commands.add_parser("status")
    commands.add_parser("disable")
    commands.add_parser("refresh")
    lookup = commands.add_parser("search")
    lookup.add_argument("query")
    lookup.add_argument("--collection", choices=COLLECTIONS, default="memory")
    commands.add_parser("summary-preview")
    enable = commands.add_parser("summary-enable")
    enable.add_argument("--cadence", action="append", choices=CADENCES, required=True)
    enable.add_argument("--time", type=schedule_time, default="07:00")
    commands.add_parser("summary-disable")
    job = commands.add_parser("scheduled")
    job.add_argument("--task", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    os.umask(0o077)
    if args.action == "plan":
        for host in ("claude", "codex"):
            path = hook_file(host)
            _, legacy = hook_config(path, host, False)
            print(f"{host}: {path} (standalone hooks: {'yes' if legacy else 'no'})")
        return
    if args.action == "search":
        config = read_json(CONFIG)
        if not config:
            raise ValueError("Run setup first.")
        search(config, args.query, args.collection)
        return
    with exclusive(ROOT / "manage.lock"):
        config = read_json(CONFIG, {})
        if args.action == "status":
            print(json_text(config or {"active": False}))
            if config:
                for host, raw_path in config["hook_files"].items():
                    path = Path(raw_path)
                    current = read_json(path, {}).get("hooks", {})
                    registered = sum(any(managed_handler(handler) for handler in group["hooks"])
                                     for groups in current.values() for group in groups)
                    print(f"{host}: {registered}/{len(EVENTS)} memory hook registrations in {path}")
                if config.get("summary"):
                    loaded = (windows_schedule.loaded() if WINDOWS else
                              launchctl("print", f"{DOMAIN}/{LABEL}").returncode == 0)
                    print(f"Summary job: {'loaded' if loaded else 'missing'}")
        elif args.action == "setup":
            setup(args)
        elif not config:
            raise ValueError("Run setup first.")
        elif args.action in ("disable", "summary-disable"):
            remove_schedule()
            config.pop("summary", None)
            if args.action == "disable":
                config["active"] = False
                save_hooks({Path(path): hook_config(Path(path), host, False)[0]
                            for host, path in config["hook_files"].items()})
            write_json(CONFIG, config)
        elif args.action == "refresh":
            if config.get("index"):
                refresh(config["index"])
            else:
                print("Markdown search reads the vault directly. No index to refresh.")
        elif args.action == "summary-preview":
            preview()
        elif args.action == "summary-enable":
            if not config.get("active"):
                raise ValueError("Run setup before scheduling summaries.")
            enable_summary(config, args)
        elif args.action == "scheduled":
            scheduled(config)


def cli():
    try:
        main()
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError) as error:
        print(f"Obsidian Memory: {error}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    if WINDOWS and sys.argv[1:] == ["scheduled", "--task"]:
        STATE.mkdir(parents=True, exist_ok=True)
        with (STATE / "summary.log").open("a", encoding="utf-8", buffering=1) as log:
            with redirect_stdout(log), redirect_stderr(log):
                cli()
    else:
        cli()
