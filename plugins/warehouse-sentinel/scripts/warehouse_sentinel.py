#!/usr/bin/env python3
"""Shared Snowflake SQL and Cortex REST client for Warehouse Sentinel."""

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
from contextlib import contextmanager
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import HTTPRedirectHandler, Request, build_opener


IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_$]{0,254}")
LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
AGENT = re.compile(rf"{IDENTIFIER.pattern}(?:\.{IDENTIFIER.pattern}){{2}}")
ADMIN_ROLES = {"ACCOUNTADMIN", "SECURITYADMIN", "USERADMIN", "SYSADMIN", "ORGADMIN", "GLOBALORGADMIN"}
ACCOUNT_SQL = "CURRENT_ORGANIZATION_NAME() || ':' || CURRENT_ACCOUNT()"
IDENTITY_SQL = f"SELECT {ACCOUNT_SQL} AS ACCOUNT_KEY, CURRENT_ROLE() AS ACTIVE_ROLE;"
MAX_INPUT_BYTES = 32_768
CLIENTS = ("codex", "claude-code", "terminal")
CORTEX_TOKEN = "WAREHOUSE_SENTINEL_CORTEX_PAT"
FEEDBACK_TOKEN = "WAREHOUSE_SENTINEL_FEEDBACK_PAT"
REQUEST_ID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
ACCOUNT_HOST_SQL = "CURRENT_ORGANIZATION_NAME() || '-' || CURRENT_ACCOUNT_NAME() AS ACCOUNT_HOST"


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


def run_snow(profile, sql, *, locks=(), env=None):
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
    if env is None:
        env = {key: value for key, value in os.environ.items() if key not in {CORTEX_TOKEN, FEEDBACK_TOKEN}}
    result = subprocess.run(
        command, input=sql, stdout=subprocess.PIPE, text=True,
        pass_fds=locks, env=env,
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


def configured_agent(args, profile):
    agent = args.agent.upper()
    if agent not in profile["agents"]:
        raise GuardError("That Cortex Agent is outside this account's configured agent list.")
    return agent


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@contextmanager
def cortex_connection(root, profile, config_lock, attribution, statement):
    env = dict(os.environ)
    token = env.pop(CORTEX_TOKEN, "").strip()
    legacy_token = env.pop(FEEDBACK_TOKEN, "").strip()
    token = token or legacy_token
    if not token:
        raise GuardError(f"Set {CORTEX_TOKEN} to a Snowflake PAT restricted to the configured role.")
    tag = json.dumps(attribution, separators=(",", ":"))
    with request_slot(root, profile) as slot:
        row = run_snow(profile, guarded_sql(profile, statement, tag), locks=(config_lock, slot), env=env)[0]
        host = str(row["ACCOUNT_HOST"] or "").lower().replace("_", "-")
        if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", host):
            raise GuardError("Snowflake returned an unsupported account hostname for the Cortex API.")
        headers = {
            "Authorization": f"Bearer {token}",
            "X-Snowflake-Authorization-Token-Type": "PROGRAMMATIC_ACCESS_TOKEN",
            "X-Snowflake-Role": profile["role"],
            "Content-Type": "application/json",
        }
        yield f"https://{host}.snowflakecomputing.com", headers, row


def agent_route(name):
    database, schema, agent = map(quote, name.split("."))
    return f"/api/v2/databases/{database}/schemas/{schema}/agents/{agent}"


@contextmanager
def post_cortex(origin, route, headers, body, operation, *, stream=False, timeout=30):
    accept = "text/event-stream" if stream else "application/json"
    request = Request(
        origin + route, data=json.dumps(body).encode("utf-8"),
        headers={**headers, "Accept": accept}, method="POST",
    )
    try:
        with build_opener(NoRedirect()).open(request, timeout=timeout) as response:
            if response.status not in {200, 201}:
                raise GuardError(f"Snowflake {operation} returned unexpected HTTP {response.status}.")
            yield response
    except HTTPError as error:
        error.close()
        raise GuardError(f"Snowflake {operation} returned HTTP {error.code}. Check the token, role, and request.") from None
    except (URLError, OSError):
        raise GuardError(f"Could not confirm Snowflake {operation}. Check Snowflake before retrying.") from None


def stream_events(response):
    event = ""
    data = []
    for raw in response:
        line = raw.decode("utf-8").rstrip("\r\n")
        if not line:
            if data:
                yield event, "\n".join(data)
            event, data = "", []
        elif line.startswith("event:"):
            event = line[6:].lstrip(" ")
        elif line.startswith("data:"):
            data.append(line[5:].removeprefix(" "))


def read_agent_stream(response):
    final = None
    assistant_id = None
    for event, data in stream_events(response):
        if event == "response.text.delta":
            delta = json.loads(data).get("text", "")
            safe_text = "".join(char for char in delta if char.isprintable() or char in "\n\t")
            print(safe_text, end="", file=sys.stderr, flush=True)
        elif event == "metadata":
            metadata = json.loads(data).get("metadata", {})
            if metadata.get("role") == "assistant":
                assistant_id = metadata.get("message_id")
        elif event == "response":
            final = json.loads(data)
        elif event == "error":
            code = json.loads(data).get("code", "unknown")
            raise GuardError(f"Cortex Agent returned a stream error (code {code}).")
        elif event == "done" and data == "[DONE]" and isinstance(final, dict):
            print(file=sys.stderr)
            if assistant_id is not None:
                final.setdefault("metadata", {}).setdefault("assistant_message_id", assistant_id)
            return final
    raise GuardError("Cortex Agent stream ended before a complete reply was confirmed. Check the thread before retrying.")


def run_chat(args, root, profile, config_lock, attribution):
    agent = configured_agent(args, profile)
    if (args.thread_id is None) != (args.parent_message_id is None):
        raise GuardError("Supply both --thread-id and --parent-message-id to continue a chat.")
    question = read_input()
    statement = f"SELECT {ACCOUNT_HOST_SQL}"
    with cortex_connection(root, profile, config_lock, attribution, statement) as (origin, headers, _):
        thread_id = args.thread_id
        if thread_id is None:
            with post_cortex(origin, "/api/v2/cortex/threads", headers, {}, "thread creation") as response:
                thread_id = json.load(response)["thread_id"]
            if type(thread_id) is not int or thread_id < 1:
                raise GuardError("Snowflake did not return a valid Cortex thread ID.")
        body = {
            "thread_id": thread_id,
            "parent_message_id": args.parent_message_id or 0,
            "messages": [{"role": "user", "content": [{"type": "text", "text": question}]}],
            "stream": args.stream,
            "client_metadata": attribution,
        }
        with post_cortex(
            origin, f"{agent_route(agent)}:run", headers, body, "agent run",
            stream=args.stream, timeout=930,
        ) as response:
            request_id = response.headers.get("X-Snowflake-Request-ID")
            result = read_agent_stream(response) if args.stream else json.load(response)
    if not isinstance(result, dict):
        raise GuardError("Snowflake returned an unexpected Cortex Agent response.")
    if result.get("error") or result.get("status") not in {None, "completed"}:
        message = result.get("error") or result.get("message") or "Cortex Agent run did not complete."
        raise GuardError(json.dumps(message) if isinstance(message, dict) else str(message))
    metadata = result.setdefault("metadata", {})
    metadata.setdefault("thread_id", thread_id)
    if request_id and REQUEST_ID.fullmatch(request_id):
        metadata["request_id"] = request_id
    return result


def submit_feedback(args, root, profile, config_lock, attribution):
    name = configured_agent(args, profile)
    database, schema, agent = name.split(".")
    if args.request_id and args.assistant_message_id is not None:
        raise GuardError("Choose either --request-id or the thread and assistant message IDs.")
    if not args.request_id and (args.thread_id is None or args.assistant_message_id is None):
        raise GuardError("Provide --request-id or both --thread-id and --assistant-message-id.")
    comment = read_input() if args.comment_stdin else None
    request_id_attribute = 'RECORD_ATTRIBUTES:"snow.ai.observability.agent.request_id"::STRING'
    target = sql_literal(args.request_id) if args.request_id else f"""(
        SELECT IFF(COUNT(DISTINCT {request_id_attribute}) = 1, MIN({request_id_attribute}), NULL)
        FROM TABLE(SNOWFLAKE.LOCAL.GET_AI_OBSERVABILITY_EVENTS(
            {sql_literal(database)}, {sql_literal(schema)}, {sql_literal(agent)}, 'CORTEX AGENT'))
        WHERE RECORD:name = 'AgentV2RequestResponseInfo'
          AND RECORD_ATTRIBUTES:"snow.ai.observability.agent.thread_id"::NUMBER = {args.thread_id}
          AND RECORD_ATTRIBUTES:"snow.ai.observability.agent.message_id"::NUMBER = {args.assistant_message_id}
    )"""
    statement = f"SELECT {ACCOUNT_HOST_SQL}, {target} AS ORIG_REQUEST_ID"
    with cortex_connection(root, profile, config_lock, attribution, statement) as (origin, headers, row):
        original = row["ORIG_REQUEST_ID"]
        if not isinstance(original, str) or not REQUEST_ID.fullmatch(original):
            raise GuardError("No unique Cortex request ID was found for that reply. Wait for its trace or supply --request-id.")
        body = {"orig_request_id": original, "positive": args.rating == "up"}
        if args.thread_id is not None:
            body["thread_id"] = args.thread_id
        if comment is not None:
            body["feedback_message"] = comment
        with post_cortex(origin, f"{agent_route(name)}:feedback", headers, body, "feedback"):
            pass
    return {"status": "submitted", "orig_request_id": original, "rating": args.rating}


def execute(args, root, profile, config_lock):
    attribution = {
        "app": "warehouse-sentinel",
        "client": args.client,
        "workload": profile["workload"],
        "operation": args.command,
    }
    if args.command == "feedback":
        return submit_feedback(args, root, profile, config_lock, attribution)
    if args.command == "chat":
        return run_chat(args, root, profile, config_lock, attribution)
    if args.command == "doctor":
        statement = IDENTITY_SQL
    else:
        statement = read_input()
        if not re.match(r"(?ai)^(SELECT|SHOW|DESCRIBE|DESC)\b", statement):
            raise GuardError("SQL must begin with SELECT, SHOW, DESCRIBE, or DESC. Request blocked before Snowflake.")
    tag = json.dumps(attribution, separators=(",", ":"))
    with request_slot(root, profile) as slot:
        return run_snow(profile, guarded_sql(profile, statement, tag), locks=(config_lock, slot))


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
        ("feedback", "Give a Cortex Agent reply a thumbs up or down."),
    ):
        action = commands.add_parser(command, help=help_text)
        action.add_argument("--account", type=account_name, required=True)
        if command != "instructions":
            action.add_argument("--client", choices=CLIENTS, default="terminal")
        if command in {"chat", "feedback"}:
            action.add_argument("--agent", type=agent, required=True)
            action.add_argument("--thread-id", type=integer_at_least(1))
        if command == "chat":
            action.add_argument("--parent-message-id", type=integer_at_least(0))
            action.add_argument("--stream", action="store_true", help="Show live answer text on stderr and final JSON on stdout.")
        if command == "feedback":
            action.add_argument("--rating", choices=("up", "down"), required=True)
            action.add_argument("--request-id", type=matching(REQUEST_ID, "a Snowflake Cortex request UUID"))
            action.add_argument("--assistant-message-id", type=integer_at_least(1))
            action.add_argument("--comment-stdin", action="store_true", help="Read an optional written comment from stdin.")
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
