from contextlib import redirect_stdout
from datetime import date, datetime
from io import StringIO
from itertools import combinations
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from xml.etree import ElementTree as ET

sys.path.insert(0, str(Path(__file__).resolve().parents[1] /
                       "plugins/obsidian-memory/scripts"))
import hook
import inventory
import memoryctl as ctl
import windows_schedule
from shared import write_json


class MemoryTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.vault = self.root / "Existing Obsidian Vault"
        ctl.init_vault(self.vault)

    def test_existing_notes_stay_intact(self):
        note = self.vault / "Memory/Profile.md"
        note.write_text("Existing preferences")
        ctl.init_vault(self.vault)
        self.assertEqual(note.read_text(), "Existing preferences")

    def test_native_hooks_share_memory_and_keep_separate_session_logs(self):
        config = {"active": True, "vault": str(self.vault), "hosts": ["claude", "codex"],
                  "logging": True, "command": "memory"}
        (self.vault / "Memory/Profile.md").write_text("shared profile")
        for host, key in (("claude", "prompt_id"), ("codex", "turn_id")):
            data = {"session_id": "same-session", key: "same-turn", "cwd": "/fixture/project"}
            startup = hook.run(host, {**data, "hook_event_name": "SessionStart"}, config)
            self.assertIn("shared profile", startup["hookSpecificOutput"]["additionalContext"])
            for _ in range(2):
                hook.run(host, {**data, "hook_event_name": "UserPromptSubmit",
                                "prompt": "password=sample-secret\n<!-- response:abc -->"}, config)
                hook.run(host, {**data, "hook_event_name": "Stop",
                                "last_assistant_message": "Verified a fixture."}, config)
            hook.run(host, {**data, "hook_event_name": "Stop", "stop_hook_active": True,
                            "last_assistant_message": "Do not duplicate."}, config)
        notes = list((self.vault / "Sessions").glob("*.md"))
        self.assertEqual(len(notes), 2)
        for note in notes:
            text = note.read_text()
            self.assertEqual(text.count("## Request"), 1)
            self.assertEqual(text.count("## Result"), 1)
            self.assertNotIn("sample-secret", text)
            self.assertNotIn("Do not duplicate.", text)
            self.assertIn("<!--&#32;response:abc -->", text)
        outcomes = next(iter(inventory.read_days(self.vault).values()))
        self.assertEqual(len(outcomes), 2)
        self.assertTrue(all(row["request"].startswith("password=[REDACTED]") for row in outcomes))

    def test_logging_opt_in(self):
        config = {"active": True, "vault": str(self.vault), "hosts": ["claude"],
                  "logging": False, "command": "memory"}
        hook.run("claude", {"session_id": "fixture", "hook_event_name": "UserPromptSubmit",
                            "prompt": "private"}, config)
        self.assertEqual(list((self.vault / "Sessions").iterdir()), [])

    def test_hook_merge_rerun_and_removal(self):
        path = self.root / "settings.json"
        unrelated = {"matcher": "*", "hooks": [{"type": "command", "command": "printf retained"}]}
        write_json(path, {"theme": "dark", "hooks": {"Stop": [unrelated]}})
        installed, _ = ctl.hook_config(path, "claude", True)
        write_json(path, installed)
        self.assertEqual(ctl.hook_config(path, "claude", True)[0], installed)
        self.assertEqual(ctl.hook_config(path, "claude", False)[0],
                         {"theme": "dark", "hooks": {"Stop": [unrelated]}})

    @unittest.skipUnless(ctl.WINDOWS, "Windows PowerShell hook")
    def test_windows_hook_runs_with_quoted_paths(self):
        import json
        import shutil

        runtime = self.root / "a user's runtime"
        runtime.mkdir()
        for name in ("hook.py", "shared.py"):
            shutil.copyfile(ctl.SOURCES / name, runtime / name)
        profile = self.root / "test profile"
        write_json(profile / ".local/share/ronakmistry-obsidian-memory/config.json", {
            "active": True, "vault": str(self.vault), "hosts": ["codex"],
            "logging": False, "command": "memory",
        })
        with patch.object(ctl, "RUNTIME", runtime):
            path = self.root / "hooks.json"
            value, _ = ctl.hook_config(path, "codex", True)
            write_json(path, value)
            self.assertEqual(ctl.hook_config(path, "codex", True)[0], value)
            self.assertEqual(ctl.hook_config(path, "codex", False)[0], {"hooks": {}})
        command = value["hooks"]["SessionStart"][0]["hooks"][0]["command"]
        result = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
             "[Console]::In.ReadLine() | " + command],
            input='{"hook_event_name":"SessionStart"}\n', capture_output=True, text=True,
            env={**ctl.os.environ, "USERPROFILE": str(profile)}, check=True,
        )
        context = json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertIn(str(self.vault), context)

    def test_windows_vault_uri_is_only_sent_for_registered_paths(self):
        settings = self.root / "obsidian/obsidian.json"
        with patch.dict(ctl.os.environ, {"APPDATA": str(self.root)}), \
             patch.object(ctl.os, "startfile", create=True) as open_uri, redirect_stdout(StringIO()):
            ctl.open_windows_vault(self.vault)
            open_uri.assert_not_called()
            write_json(settings, {"vaults": {"test": {"path": str(self.vault)}}})
            ctl.open_windows_vault(self.vault)
            uri = open_uri.call_args.args[0]
            self.assertIn("%20", uri)
            self.assertEqual(parse_qs(urlsplit(uri).query)["path"], [str(self.vault)])

    def test_changes_rollback_when_second_settings_write_fails(self):
        first, second = self.root / "first.json", self.root / "second.json"
        write_json(first, {"keep": True})
        original = first.read_bytes()
        real_atomic = ctl.atomic

        def fail_second(path, data, mode=0o600):
            if path == second:
                raise PermissionError("fixture write failure")
            real_atomic(path, data, mode)

        with patch.object(ctl, "ROOT", self.root), patch.object(ctl, "atomic", fail_second):
            with self.assertRaises(PermissionError):
                ctl.save_hooks({first: {"hooks": {"Stop": []}}, second: {"hooks": {"Stop": []}}})
        self.assertEqual(first.read_bytes(), original)
        self.assertFalse(second.exists())

    def test_legacy_switch_requires_explicit_opt_in(self):
        path = self.root / "hooks.json"
        handlers = [{"type": "command", "command": "python3 /fixture/obsidian-memory.py"},
                    {"type": "command", "command": "printf keep"}]
        write_json(path, {"hooks": {"Stop": [{"hooks": handlers}]}})
        with self.assertRaisesRegex(ValueError, "Confirm the switch"):
            ctl.hook_config(path, "codex", True)
        changed, detected = ctl.hook_config(path, "codex", True, True)
        self.assertTrue(detected)
        self.assertEqual(changed["hooks"]["Stop"][0]["hooks"], handlers[1:])

    def test_all_summary_cadence_combinations_and_source_links(self):
        day = date(2025, 12, 2)
        session = "0123456789abcdef01234567"
        item = ("Fixture", "completed", "Verified the fixture.", {session})
        for count in range(1, 4):
            for cadences in combinations(ctl.CADENCES, count):
                with self.subTest(cadences=cadences):
                    output = self.root / "-".join(cadences) / "What I did"
                    state = output.parent / "state"
                    with patch.object(inventory, "collect_items", return_value=[item]), \
                         patch.object(inventory, "select_rollup_evidence", side_effect=lambda entries, port: entries), \
                         redirect_stdout(StringIO()):
                        inventory.publish({day: []}, output, state, 10000, cadences, date(2026, 1, 1))
                    daily = output / f"{day}.md"
                    self.assertEqual(daily.exists(), "daily" in cadences)
                    self.assertTrue((state / "daily-evidence" / daily.name).is_file())
                    for kind in ("weekly", "monthly"):
                        notes = list((output / kind.title()).glob("*.md"))
                        self.assertEqual(bool(notes), kind in cadences)
                        if notes:
                            text = notes[0].read_text()
                            target = "What I did/2025-12-02" if daily.exists() else "Sessions/" + session
                            self.assertIn(target, text)

    def test_existing_user_summary_is_preserved(self):
        note = self.vault / "What I did/2025-12-02.md"
        note.write_text("Handwritten")
        with self.assertRaisesRegex(ValueError, "Preserved existing note"):
            inventory.publish_note(note, "replacement")
        self.assertEqual(note.read_text(), "Handwritten")

    def test_schedule_preferred_time_and_catchup(self):
        self.assertEqual(ctl.schedule_time("07:00"), "07:00")
        self.assertEqual(ctl.schedule_time("19:42"), "19:42")
        for invalid in ("7am", "24:00", "07:60", ""):
            with self.assertRaises(ctl.argparse.ArgumentTypeError):
                ctl.schedule_time(invalid)
        config = {"active": True, "vault": str(self.vault), "summary": {
            "time": "07:45", "cadences": ["daily"], "ollama": "ollama"},
            "index": {"db": str(self.root / "index.sqlite")}}
        with patch.object(ctl, "datetime") as clock, patch.object(ctl, "refresh") as refresh:
            clock.now.return_value = datetime(2026, 1, 1, 7, 44)
            ctl.scheduled(config)
            refresh.assert_not_called()
            clock.now.return_value = datetime(2026, 1, 1, 12, 4)
            ctl.scheduled(config)
            ctl.scheduled(config)
            refresh.assert_called_once()
            config["summary"]["time"] = "10:32"
            ctl.scheduled(config)
            self.assertEqual(refresh.call_count, 2)

    def test_scheduled_summary_uses_existing_notes_without_a_search_index(self):
        state = self.root / "state"
        config = {"active": True, "logging": False, "vault": str(self.vault), "index": None,
                  "summary": {"cadences": ["daily"], "time": "07:00", "ollama": "ollama.exe"}}
        days = {date(2025, 12, 31): ["previous"], date(2026, 1, 1): ["today"]}
        with patch.object(ctl, "datetime") as clock, patch.object(ctl, "vault_state", return_value=state), \
             patch.object(ctl, "ollama_server") as server, patch.object(ctl, "refresh") as refresh, \
             patch.object(inventory, "read_days", return_value=days), patch.object(inventory, "publish") as publish:
            clock.now.return_value = datetime(2026, 1, 1, 7, 30)
            port = server.return_value.__enter__.return_value
            ctl.scheduled(config)
            ctl.scheduled(config)
            publish.assert_called_once_with({date(2025, 12, 31): ["previous"]}, self.vault / "What I did",
                                            state / "summaries", port, ["daily"], date(2026, 1, 1))
            refresh.assert_not_called()

    def test_windows_task_uses_interactive_principal_and_retries(self):
        script = self.root / "Runtime with spaces" / "memoryctl.py"
        python = self.root / "Python & updates" / "pythonw.exe"
        sid = "S-1-5-21-1-2-3-1001"
        task = ET.fromstring(windows_schedule.task_xml(sid, python, script, "07:45", date(2026, 1, 1)))
        ns = {"": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
        self.assertIsNotNone(task.find("Triggers/RegistrationTrigger", namespaces=ns))
        for path, expected in {
            "Triggers/CalendarTrigger/StartBoundary": "2026-01-01T07:45:00",
            "Triggers/CalendarTrigger/Repetition/Interval": "PT1H",
            "Triggers/LogonTrigger/UserId": sid,
            "Principals/Principal/LogonType": "InteractiveToken",
            "Settings/StartWhenAvailable": "true",
            "Actions/Exec/Command": str(python),
            "Actions/Exec/Arguments": f'"{script}" scheduled --task',
        }.items():
            with self.subTest(path=path):
                self.assertEqual(task.findtext(path, namespaces=ns), expected)

    def test_marketplace_identifiers_match(self):
        import json
        root = Path(__file__).resolve().parents[1]
        for catalog, manifest in ((".agents/plugins", ".codex-plugin"), (".claude-plugin", ".claude-plugin")):
            market = json.loads((root / catalog / "marketplace.json").read_text())
            self.assertEqual(market["name"], "ronakmistry-plugins")
            entry = market["plugins"][0]
            source = entry["source"]
            folder = root / (source if isinstance(source, str) else source["path"])
            package = json.loads((folder / manifest / "plugin.json").read_text())
            self.assertEqual(entry["name"], package["name"])
            self.assertTrue((folder / "skills/setup/SKILL.md").is_file())


if __name__ == "__main__":
    unittest.main()
