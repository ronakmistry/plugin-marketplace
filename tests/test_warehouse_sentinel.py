import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch


SCRIPT = Path(__file__).resolve().parents[1] / "plugins/warehouse-sentinel/scripts/warehouse_sentinel.py"
AGENT = "DEMO.ANALYTICS.SALES"
REQUEST_ID = "aa123456-789a-a1a2-1234-a1a234a56789"
SPEC = importlib.util.spec_from_file_location("warehouse_sentinel", SCRIPT)
sentinel = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(sentinel)


def response_context(response):
    context = MagicMock()
    context.__enter__.return_value = response
    return context


FAKE_SNOW = """#!/usr/bin/env python3
import json, os, sys, time
from pathlib import Path
sql = sys.stdin.read()
root = Path(os.environ["XDG_CONFIG_HOME"])
with (root / "calls.jsonl").open("a") as log:
    log.write(json.dumps({"args": sys.argv[1:], "sql": sql}) + "\\n")
if sql.startswith("SELECT CURRENT_ORGANIZATION_NAME"):
    print(json.dumps([{"ACCOUNT_KEY": "ORG:LOCATOR", "ACTIVE_ROLE": "READER"}]))
elif hold := os.environ.get("FAKE_SNOW_HOLD"):
    (root / "started").touch()
    while not (root / "release").exists():
        time.sleep(0.01)
    print("[]")
else:
    print('[{"N": 1}]')
"""


class WarehouseSentinelTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        snow = self.root / "snow"
        snow.write_text(FAKE_SNOW)
        snow.chmod(0o755)
        self.env = {**os.environ, "XDG_CONFIG_HOME": str(self.root), "PATH": f"{self.root}:{os.environ['PATH']}"}
        self.setup_args = [
            "--connection", "sandbox", "--role", "READER", "--warehouse", "WH",
            "--auth", "oauth", "--max-concurrency", "1", "--agent", AGENT,
        ]
        self.run_guard("setup", *self.setup_args, check=True)

    def command(self, command, *args, account="demo"):
        return [sys.executable, str(SCRIPT), command, "--account", account, *args]

    def run_guard(self, command, *args, account="demo", text="", check=False, env=None):
        return subprocess.run(
            self.command(command, *args, account=account),
            env=self.env if env is None else env, input=text, text=True, capture_output=True, check=check,
        )

    def calls(self):
        return [json.loads(line) for line in (self.root / "calls.jsonl").read_text().splitlines()]

    def test_roles_tags_and_transport(self):
        content = "SELECT 'a; \\ $ $ café' AS value; -- no shell expansion"
        result = self.run_guard("sql", "--client", "codex", text=content, check=True)
        call = self.calls()[-1]
        self.assertEqual(json.loads(result.stdout), [{"N": 1}])
        self.assertIn(["--role", "READER"], list(map(list, zip(call["args"], call["args"][1:]))))
        self.assertIn("--secondary-roles", call["args"])
        self.assertIn("refresh_token session:role:READER", call["args"])
        self.assertIn("ORG:LOCATOR", call["sql"])
        tag = re.search(r"QUERY_TAG = '([^']+)'", call["sql"])[1]
        self.assertEqual(json.loads(tag), {
            "app": "warehouse-sentinel", "client": "codex", "workload": "interactive", "operation": "sql",
        })
        self.assertNotIn(content, call["sql"])
        self.assertIn(content.encode().hex(), call["sql"])

    def test_blocks_role_switch_and_unlisted_agent_without_contact(self):
        for command, args, text in [
            ("sql", (), "USE ROLE ACCOUNTADMIN"),
            ("chat", ("--agent", "DEMO.ANALYTICS.OTHER"), "hello"),
            ("chat", ("--agent", AGENT, "--thread-id", "12"), "hello"),
        ]:
            with self.subTest(command=command, args=args):
                self.assertEqual(self.run_guard(command, *args, text=text).returncode, 1)
        self.assertEqual(len(self.calls()), 1)

    def test_account_instructions(self):
        instructions = self.root / "warehouse-sentinel/demo.instructions.md"
        instructions.write_text("Only report complete months.\n")
        self.run_guard("setup", *self.setup_args, check=True)
        self.assertEqual(self.run_guard("instructions", check=True).stdout, instructions.read_text())
        self.assertNotEqual(self.run_guard("setup", *self.setup_args, account="alias").returncode, 0)

    def test_rest_chat_continues_thread_and_returns_native_request_id(self):
        self.check_chat(continuing=True, stream=False)

    def test_rest_chat_creates_thread_and_streams_text(self):
        self.check_chat(continuing=False, stream=True)

    def check_chat(self, *, continuing, stream):
        args = SimpleNamespace(
            command="chat", client="claude-code", agent=AGENT, stream=stream,
            thread_id=45 if continuing else None, parent_message_id=67 if continuing else None,
        )
        profile = {"agents": [AGENT], "role": "READER", "account_key": "ORG:LOCATOR",
                   "max_concurrency": 1, "workload": "demo"}
        opener = MagicMock()
        thread_response = MagicMock(status=201)
        thread_response.read.return_value = b'{"thread_id":45}'
        run_response = MagicMock(status=200, headers={"X-Snowflake-Request-ID": REQUEST_ID})
        result = {"status": "completed", "metadata": {"assistant_message_id": 68}}
        run_response.read.return_value = json.dumps(result).encode()
        run_response.__iter__.side_effect = lambda: iter([
            b"event: response.text.delta\n", b'data: {"text":"Answer"}\n', b"\n",
            b"event: response\n", b'data: {"status":"completed"}\n', b"\n",
            b"event: metadata\n", b'data: {"metadata":{"role":"assistant","message_id":68}}\n', b"\n",
            b"event: done\n", b"data: [DONE]\n", b"\n",
        ])
        responses = [run_response] if continuing else [thread_response, run_response]
        opener.open.side_effect = [
            response_context(mock_response) for mock_response in responses
        ]
        with (
            patch.dict(os.environ, {sentinel.CORTEX_TOKEN: "fake-token"}),
            patch.object(sentinel, "read_input", return_value="What's the total? 💡"),
            patch.object(sentinel, "run_snow", return_value=[{"ACCOUNT_HOST": "ORG-DEMO_ACCOUNT"}]) as snow,
            patch.object(sentinel, "build_opener", return_value=opener),
            patch.object(sys, "stderr", new_callable=io.StringIO) as stderr,
        ):
            chat = sentinel.execute(args, self.root, profile, 0)
        self.assertEqual(chat["metadata"], {"thread_id": 45, "assistant_message_id": 68, "request_id": REQUEST_ID})
        self.assertEqual(stderr.getvalue(), "Answer\n" if stream else "")
        self.assertEqual(snow.call_count, 1)
        self.assertNotIn(sentinel.CORTEX_TOKEN, snow.call_args.kwargs["env"])
        wrapped_sql = snow.call_args.args[1]
        statement = bytes.fromhex(re.search(r"TO_BINARY\('([a-f0-9]+)', 'HEX'\)", wrapped_sql)[1]).decode()
        self.assertEqual(statement, f"SELECT {sentinel.ACCOUNT_HOST_SQL}")
        requests = [call.args[0] for call in opener.open.call_args_list]
        self.assertEqual(len(requests), 1 if continuing else 2)
        if not continuing:
            self.assertTrue(requests[0].full_url.endswith("/api/v2/cortex/threads"))
        request = requests[-1]
        self.assertEqual(request.full_url, "https://org-demo-account.snowflakecomputing.com"
                         "/api/v2/databases/DEMO/schemas/ANALYTICS/agents/SALES:run")
        self.assertEqual(request.get_header("X-snowflake-role"), "READER")
        payload = json.loads(request.data)
        self.assertEqual(payload, {
            "thread_id": 45, "parent_message_id": 67 if continuing else 0, "stream": stream,
            "messages": [{"role": "user", "content": [{"type": "text", "text": "What's the total? 💡"}]}],
            "client_metadata": {"app": "warehouse-sentinel", "client": "claude-code",
                                "workload": "demo", "operation": "chat"},
        })

    def test_preview_account_settings_are_reused(self):
        current = self.root / "warehouse-sentinel"
        previous = self.root / "snowflake-guard"
        current.rename(previous)
        instructions = previous / "demo.instructions.md"
        instructions.write_text("Use closed months.\n")
        self.assertEqual(self.run_guard("instructions", check=True).stdout, instructions.read_text())
        self.run_guard("sql", text="SELECT 1", check=True)
        self.assertIn('"app":"warehouse-sentinel"', self.calls()[-1]["sql"])
        self.assertFalse(current.exists())

    def test_sql_and_chat_share_a_slot(self):
        with subprocess.Popen(
            self.command("sql"), env={**self.env, "FAKE_SNOW_HOLD": "1"},
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        ) as running:
            try:
                running.stdin.write("SELECT 1")
                running.stdin.close()
                deadline = time.monotonic() + 5
                while not (self.root / "started").exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue((self.root / "started").exists())
                blocked = self.run_guard(
                    "chat", "--agent", AGENT, text="hello",
                    env={**self.env, sentinel.CORTEX_TOKEN: "fake-token"},
                )
                self.assertIn("local request slots are busy", blocked.stderr)
                self.assertEqual(blocked.returncode, 1)
                feedback = self.run_guard(
                    "feedback", "--agent", AGENT, "--request-id", REQUEST_ID, "--rating", "up",
                    env={**self.env, sentinel.FEEDBACK_TOKEN: "fake-token"},
                )
                self.assertIn("local request slots are busy", feedback.stderr)
                self.assertEqual(len(self.calls()), 2)
            finally:
                (self.root / "release").touch()
                running.wait(timeout=5)
        self.run_guard("sql", text="SELECT 1", check=True)

    def test_feedback_resolves_reply_and_posts_rating_and_comment(self):
        self.check_feedback("down", comment="Check the reporting month.", resolve=True)

    def test_feedback_accepts_a_request_id_without_monitoring_lookup(self):
        self.check_feedback("up", comment=None, resolve=False)

    def test_feedback_does_not_post_when_the_reply_trace_is_missing(self):
        args = SimpleNamespace(
            command="feedback", client="terminal", agent=AGENT, rating="down",
            request_id=None, thread_id=45, assistant_message_id=67, comment_stdin=False,
        )
        profile = {"agents": [AGENT], "role": "READER", "account_key": "ORG:LOCATOR",
                   "max_concurrency": 1, "workload": "demo"}
        rows = [{"ACCOUNT_HOST": "ORG-DEMO_ACCOUNT", "ORIG_REQUEST_ID": None}]
        with (
            patch.dict(os.environ, {sentinel.FEEDBACK_TOKEN: "fake-token"}),
            patch.object(sentinel, "run_snow", return_value=rows),
            patch.object(sentinel, "build_opener") as opener,
            self.assertRaisesRegex(sentinel.GuardError, "No unique Cortex request ID"),
        ):
            sentinel.execute(args, self.root, profile, 0)
        opener.assert_not_called()

    def check_feedback(self, rating, *, comment, resolve):
        args = SimpleNamespace(
            command="feedback", client="claude-code", agent=AGENT, rating=rating,
            request_id=None if resolve else REQUEST_ID, thread_id=45 if resolve else None,
            assistant_message_id=67 if resolve else None, comment_stdin=comment is not None,
        )
        profile = {"agents": [AGENT], "role": "READER", "account_key": "ORG:LOCATOR",
                   "max_concurrency": 1, "workload": "demo"}
        opener = MagicMock()
        opener.open.return_value.__enter__.return_value.status = 200
        rows = [{"ACCOUNT_HOST": "ORG-DEMO_ACCOUNT", "ORIG_REQUEST_ID": REQUEST_ID}]
        with (
            patch.dict(os.environ, {sentinel.FEEDBACK_TOKEN: "fake-token"}),
            patch.object(sentinel, "read_input", return_value=comment) as stdin,
            patch.object(sentinel, "run_snow", return_value=rows) as snow,
            patch.object(sentinel, "build_opener", return_value=opener),
        ):
            result = sentinel.execute(args, self.root, profile, 0)
            self.assertNotIn(sentinel.FEEDBACK_TOKEN, snow.call_args.kwargs["env"])
            wrapped_sql = snow.call_args.args[1]
            statement = bytes.fromhex(re.search(r"TO_BINARY\('([a-f0-9]+)', 'HEX'\)", wrapped_sql)[1]).decode()
            self.assertEqual("GET_AI_OBSERVABILITY_EVENTS" in statement, resolve)
            if resolve:
                self.assertIn('agent.thread_id"::NUMBER = 45', statement)
                self.assertIn('agent.message_id"::NUMBER = 67', statement)
            self.assertEqual(stdin.called, comment is not None)
            self.assertEqual(result, {"status": "submitted", "orig_request_id": REQUEST_ID, "rating": rating})
            request = opener.open.call_args.args[0]
            self.assertEqual(request.full_url, "https://org-demo-account.snowflakecomputing.com"
                             "/api/v2/databases/DEMO/schemas/ANALYTICS/agents/SALES:feedback")
            self.assertEqual(request.get_method(), "POST")
            self.assertEqual(request.get_header("X-snowflake-role"), "READER")
            expected = {"orig_request_id": REQUEST_ID, "positive": rating == "up"}
            if resolve:
                expected["thread_id"] = 45
            if comment is not None:
                expected["feedback_message"] = comment
            self.assertEqual(json.loads(request.data), expected)
