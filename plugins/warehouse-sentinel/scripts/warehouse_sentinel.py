#!/usr/bin/env python3
"""Shared Snowflake CLI wrapper for the Warehouse Sentinel plugin."""

import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
from contextlib import contextmanager
from pathlib import Path


IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_$]{0,254}")
LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
AGENT = re.compile(rf"{IDENTIFIER.pattern}(?:\.{IDENTIFIER.pattern}){{2}}")
ADMIN_ROLES = {"ACCOUNTADMIN", "SECURITYADMIN", "USERADMIN", "SYSADMIN", "ORGADMIN", "GLOBALORGADMIN"}
ACCOUNT_SQL = "CURRENT_ORGANIZATION_NAME() || ':' || CURRENT_ACCOUNT()"
IDENTITY_SQL = f"SELECT {ACCOUNT_SQL} AS ACCOUNT_KEY, CURRENT_ROLE() AS ACTIVE_ROLE;"
MAX_INPUT_BYTES = 32_768
CLIENTS = ("codex", "claude-code", "terminal")


class GuardError(Exception):
    pass


def state_dir():
    parent = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    root = parent / "warehouse-sentinel"
    legacy = parent / "snowflake-guard"
    # Reuse early preview settings and request locks in place.
    if not root.exists() and (legacy / "accounts.json").is_file():
        return legacy
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    return root


@contextmanager
def configuration(root, *, write=False):
    path = root / "accounts.json"
    with (root / "accounts.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
        profiles = json.loads(path.read_text()) if path.exists() else {}
        yield profiles, lock.fileno()
        if write:
            with tempfile.NamedTemporaryFile(mode="w", dir=root, delete=False) as temporary:
                pending = Path(temporary.name)
                try:
                    json.dump(profiles, temporary, indent=2)
                    temporary.write("\n")
                    temporary.close()
                    pending.replace(path)
                finally:
                    pending.unlink(missing_ok=True)


@contextmanager
def request_slot(root, profile):
    account = profile["account_key"]
    # Hash the verified Snowflake account identity into a safe directory name.
    bucket = root / "slots" / hashlib.sha256(account.encode()).hexdigest()
    bucket.mkdir(mode=0o700, parents=True, exist_ok=True)
    for number in range(profile["max_concurrency"]):
        with (bucket / str(number)).open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue
            # Pass the descriptor to snow so a killed wrapper cannot release an active slot.
            yield lock.fileno()
            return
    raise GuardError(f"All {profile['max_concurrency']} local request slots are busy. Retry after one completes.")


def run_snow(profile, sql, *, locks=()):
    snow = shutil.which("snow")
    if not snow:
        raise GuardError("Install Snowflake CLI first with brew install snowflake-cli.")
    command = [
        snow, "sql", "--connection", profile["connection"], "--role", profile["role"],
        "--warehouse", profile["warehouse"], "--secondary-roles", "NONE",
        "--enable-templating", "NONE", "--stdin", "--format", "JSON", "--silent",
    ]
    if profile["auth"] == "oauth":
        command.extend([
            "--authenticator", "OAUTH_AUTHORIZATION_CODE",
            "--oauth-scope", f"refresh_token session:role:{profile['role']}",
            "--oauth-enable-refresh-tokens", "--client-store-temporary-credential",
        ])
    result = subprocess.run(
        command, input=sql, stdout=subprocess.PIPE, text=True,
        pass_fds=locks,
    )
    if result.returncode:
        if result.stdout.strip():
            print(result.stdout.rstrip(), file=sys.stderr)
        raise GuardError(f"Snowflake CLI exited with status {result.returncode}.")
    try:
        rows = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise GuardError("Snowflake CLI returned an unexpected response. Use doctor to check the connection.") from error
    if not isinstance(rows, list):
        raise GuardError("Expected a JSON array from Snowflake CLI.")
    return rows


def configure(args, root):
    if args.role.upper() in ADMIN_ROLES:
        raise GuardError("Choose a dedicated reader or custom least-privilege role.")
    profile = {
        "connection": args.connection,
        "role": args.role.upper(),
        "warehouse": args.warehouse.upper(),
        "max_concurrency": args.max_concurrency,
        "workload": args.workload,
        "auth": args.auth,
        "agents": sorted({agent.upper() for agent in args.agent}),
    }
    identity = run_snow(profile, IDENTITY_SQL)[0]
    if identity["ACTIVE_ROLE"] != profile["role"] or not identity["ACCOUNT_KEY"]:
        raise GuardError("Snowflake returned an unexpected role or account. Check the connection and grants.")
    profile["account_key"] = identity["ACCOUNT_KEY"]
    path = root / f"{args.account}.instructions.md"
    with configuration(root, write=True) as (profiles, _):
        for name, existing in profiles.items():
            if name != args.account and existing["account_key"] == profile["account_key"]:
                raise GuardError(f"This Snowflake account is already configured as {name}. Update that entry.")
        existing = profiles.get(args.account)
        if existing and existing["account_key"] != profile["account_key"]:
            raise GuardError("Choose a new local account name for this Snowflake account.")
        if not path.exists():
            path.touch(mode=0o600, exist_ok=True)
        profiles[args.account] = profile
    return {"account": args.account, "role": profile["role"], "instructions_file": str(path)}


def read_input():
    raw = sys.stdin.buffer.read(MAX_INPUT_BYTES + 1)
    if not raw.strip() or len(raw) > MAX_INPUT_BYTES or b"\x00" in raw:
        raise GuardError(f"Provide between 1 and {MAX_INPUT_BYTES} bytes of UTF-8 text on stdin.")
    return raw.decode("utf-8").strip()


def sql_literal(value):
    return "'" + value.replace("\\", "\\\\").replace("'", "''") + "'"


def guarded_sql(profile, statement, tag):
    # Hex keeps caller text out of both the CLI's SQL splitter and the scripting block.
    payload = statement.encode("utf-8").hex()
    return f"""EXECUTE IMMEDIATE $$
DECLARE
    denied EXCEPTION (-20001, 'Warehouse Sentinel account or role mismatch');
    request_sql VARCHAR DEFAULT TO_VARCHAR(TO_BINARY('{payload}', 'HEX'), 'UTF-8');
    request_result RESULTSET;
BEGIN
    IF (COALESCE({ACCOUNT_SQL}, '') <> {sql_literal(profile["account_key"])}
        OR COALESCE(CURRENT_ROLE(), '') <> {sql_literal(profile["role"])}) THEN
        RAISE denied;
    END IF;
    ALTER SESSION SET QUERY_TAG = {sql_literal(tag)}, ABORT_DETACHED_QUERY = TRUE;
    request_result := (EXECUTE IMMEDIATE :request_sql);
    RETURN TABLE(request_result);
END;
$$;
"""


def cortex_statement(args, profile, question, attribution):
    agent = args.agent.upper()
    if agent not in profile["agents"]:
        raise GuardError("That Cortex Agent is outside this account's configured agent list.")
    if (args.thread_id is None) != (args.parent_message_id is None):
        raise GuardError("Supply both --thread-id and --parent-message-id to continue a chat.")
    body = {
        "messages": [{"role": "user", "content": [{"type": "text", "text": question}]}],
        "stream": False,
        "client_metadata": attribution,
    }
    if args.thread_id is not None:
        body.update(thread_id=args.thread_id, parent_message_id=args.parent_message_id)
    payload = sql_literal(json.dumps(body, ensure_ascii=True, separators=(",", ":")))
    return f"SELECT SNOWFLAKE.CORTEX.DATA_AGENT_RUN('{agent}', {payload}, TRUE) AS AGENT_RESPONSE"


def execute(args, root, profile, config_lock):
    attribution = {
        "app": "warehouse-sentinel",
        "request_id": uuid.uuid4().hex,
        "client": args.client,
        "workload": profile["workload"],
        "operation": args.command,
    }
    if args.command == "doctor":
        statement = IDENTITY_SQL
    else:
        content = read_input()
        if args.command == "sql":
            if not re.match(r"(?ai)^(SELECT|SHOW|DESCRIBE|DESC)\b", content):
                raise GuardError("SQL must begin with SELECT, SHOW, DESCRIBE, or DESC. Request blocked before Snowflake.")
            statement = content
        else:
            statement = cortex_statement(args, profile, content, attribution)
    tag = json.dumps(attribution, separators=(",", ":"))
    with request_slot(root, profile) as slot:
        print(f"Warehouse Sentinel request_id={attribution['request_id']}", file=sys.stderr)
        rows = run_snow(profile, guarded_sql(profile, statement, tag), locks=(config_lock, slot))
    if args.command != "chat":
        return rows
    response = json.loads(rows[0]["AGENT_RESPONSE"])
    if response.get("error") or response.get("status") in {"error", "failed"}:
        message = response.get("error") or response.get("message") or "Cortex Agent run failed."
        raise GuardError(json.dumps(message) if isinstance(message, dict) else str(message))
    return response


def matching(pattern, description):
    def validate(value):
        if not pattern.fullmatch(value):
            raise argparse.ArgumentTypeError(f"Expected {description}.")
        return value
    return validate


def integer_at_least(minimum):
    def validate(value):
        result = int(value)
        if result < minimum:
            raise argparse.ArgumentTypeError(f"Expected an integer of at least {minimum}.")
        return result

    return validate


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("accounts", help="List locally configured accounts without credentials.")
    account_name = matching(LABEL, "a short name using letters, numbers, underscores, dots, or hyphens")
    identifier = matching(IDENTIFIER, "an unquoted Snowflake identifier")
    agent = matching(AGENT, "a fully qualified unquoted DATABASE.SCHEMA.AGENT")
    setup = commands.add_parser("setup", help="Authenticate and bind an existing Snowflake CLI connection.")
    setup.add_argument("--account", type=account_name, required=True)
    setup.add_argument("--connection", type=account_name, required=True)
    setup.add_argument("--role", type=identifier, required=True)
    setup.add_argument("--warehouse", type=identifier, required=True)
    setup.add_argument("--max-concurrency", type=int, choices=range(1, 17), default=2)
    setup.add_argument("--workload", type=account_name, default="interactive")
    setup.add_argument("--auth", choices=("profile", "oauth"), default="profile")
    setup.add_argument("--agent", type=agent, action="append", default=[])
    for command, help_text in (
        ("instructions", "Read the selected account's local Markdown instructions."),
        ("doctor", "Verify the configured account and role with live Snowflake."),
        ("sql", "Run one SELECT, SHOW, or DESCRIBE statement from stdin."),
        ("chat", "Send one Cortex Agent turn from stdin."),
    ):
        action = commands.add_parser(command, help=help_text)
        action.add_argument("--account", type=account_name, required=True)
        if command != "instructions":
            action.add_argument("--client", choices=CLIENTS, default="terminal")
        if command == "chat":
            action.add_argument("--agent", type=agent, required=True)
            action.add_argument("--thread-id", type=integer_at_least(1))
            action.add_argument("--parent-message-id", type=integer_at_least(0))
    args = parser.parse_args()
    os.umask(0o077)
    try:
        root = state_dir()
        if args.command == "setup":
            result = configure(args, root)
        else:
            with configuration(root) as (profiles, config_lock):
                if args.command == "accounts":
                    result = profiles
                elif args.account not in profiles:
                    raise GuardError("Unknown local account. Run setup first.")
                elif args.command == "instructions":
                    print((root / f"{args.account}.instructions.md").read_text(), end="")
                    return 0
                else:
                    result = execute(args, root, profiles[args.account], config_lock)
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0
    except (GuardError, OSError, ValueError, KeyError, IndexError) as error:
        print(f"Warehouse Sentinel: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
