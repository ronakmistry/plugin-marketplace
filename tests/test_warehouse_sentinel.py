import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "plugins/warehouse-sentinel/scripts/warehouse_sentinel.py"
AGENT = "DEMO.ANALYTICS.SALES"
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
elif os.environ.get("FAKE_SNOW_CHAT"):
    print(json.dumps([{"AGENT_RESPONSE": json.dumps({
        "content": [{"type": "text", "text": "An answer"}],
        "metadata": {"thread_id": 45, "assistant_message_id": 67}
    })}]))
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
        self.assertIn('"client":"codex"', call["sql"])
        self.assertIn(re.search(r"request_id=([a-f0-9]+)", result.stderr)[1], call["sql"])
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

    def test_chat_and_account_instructions(self):
        instructions = self.root / "warehouse-sentinel/demo.instructions.md"
        instructions.write_text("Only report complete months.\n")
        self.run_guard("setup", *self.setup_args, check=True)
        self.assertEqual(self.run_guard("instructions", check=True).stdout, instructions.read_text())
        chat = self.run_guard(
            "chat", "--agent", AGENT, "--thread-id", "45", "--parent-message-id", "67",
            "--client", "claude-code", text="What's the total? 💡", check=True,
            env={**self.env, "FAKE_SNOW_CHAT": "1"},
        )
        self.assertEqual(json.loads(chat.stdout)["metadata"]["thread_id"], 45)
        sql = self.calls()[-1]["sql"]
        payload = bytes.fromhex(re.search(r"TO_BINARY\('([a-f0-9]+)', 'HEX'\)", sql)[1]).decode()
        self.assertIn(AGENT, payload)
        self.assertIn('"thread_id":45,"parent_message_id":67', payload)
        self.assertNotIn(instructions.read_text().strip(), payload)
        self.assertNotEqual(self.run_guard("setup", *self.setup_args, account="alias").returncode, 0)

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
                blocked = self.run_guard("chat", "--agent", AGENT, text="hello")
                self.assertIn("local request slots are busy", blocked.stderr)
                self.assertEqual(blocked.returncode, 1)
                self.assertEqual(len(self.calls()), 2)
            finally:
                (self.root / "release").touch()
                running.wait(timeout=5)
        self.run_guard("sql", text="SELECT 1", check=True)
