import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from multi_freehand.runtime import config as cfg, plugin_registry, plugins, prompts, services


class PluginPrefixFilesTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.directory = self.home / "plugins/internal/probe"
        self.shared_directory = self.home / "shared/plugins/probe"
        self.shared_directory.mkdir(parents=True)
        cfg.write_json(self.directory / "plugin.json", {
            "kind": "internal", "cli": [sys.executable, "-c", "raise SystemExit(9)"],
            "chatTurnPrefix": [sys.executable, "-c", "print('LEGACY')"],
            "taskTurnPrefix": [sys.executable, "-c", "print('LEGACY')"],
        })
        self.chat = {"id": "chat-local-a", "kind": "chat", "channel": "local", "account": "a"}
        self.task = {"id": "task-a", "kind": "task"}

    def test_shared_live_files_order_and_scope(self):
        chat_file = self.shared_directory / "CHAT_PREFIX.md"
        chat_file.write_text("  SHARED CHAT STATE\n")
        (self.directory / "TASK_PREFIX.md").write_text("SHARED TASK STATE\n")
        cfg.write_text(cfg.agent_file(self.home, self.chat["id"]), "PRIVATE NOTES")
        with mock.patch.object(plugins.subprocess, "run", side_effect=AssertionError("must not execute hooks")):
            text = prompts.turn_prefix(self.home, self.chat)
            other = prompts.turn_prefix(self.home, {**self.chat, "id": "chat-local-b"})
            task = prompts.turn_prefix(self.home, self.task)
        self.assertLess(text.index("## Other Chats"), text.index("SHARED CHAT STATE"))
        self.assertLess(text.index("SHARED CHAT STATE"), text.index("## Your AGENT.md"))
        self.assertIn(str(self.home / "shared/plugins"), text)
        self.assertIn("SHARED CHAT STATE", other)
        self.assertNotIn("PRIVATE NOTES", other)
        self.assertNotIn("SHARED TASK STATE", text)
        self.assertNotIn("SHARED TASK STATE", task)
        self.assertNotIn("SHARED CHAT STATE", task)
        chat_file.write_text("NEW STATE")
        self.assertIn("NEW STATE", prompts.turn_prefix(self.home, self.chat))
        self.assertNotIn("LEGACY", text)
        self.assertIsNone(plugin_registry.get_plugin(self.home, "probe").get("chatTurnPrefix"))

    def test_task_does_not_consult_plugins(self):
        cfg.write_text(cfg.agent_file(self.home, self.task["id"]), "TASK NOTES")
        with mock.patch.object(plugins, "turn_prefix_contributions",
                               side_effect=AssertionError("Task must not load plugins")):
            text = prompts.turn_prefix(self.home, self.task)
        self.assertEqual(text, prompts.TASK_ROLE.format(id=self.task["id"]) + "\n\n## Your AGENT.md\n\nTASK NOTES\n")
        with mock.patch.object(plugin_registry, "list_plugins",
                               side_effect=AssertionError("Task must not discover plugins")):
            self.assertEqual(plugins.turn_prefix_contributions(self.home, self.task, "task"), [])

    def test_loaded_file_lengths_match_actual_prefix_content_and_scope(self):
        shared = self.shared_directory / "CHAT_PREFIX.md"
        shared.write_text(" \n" + "字" * 2049 + "\n", encoding="utf-8")
        own = cfg.agent_file(self.home, self.chat["id"])
        cfg.write_text(own, "a" * 2048)
        loaded = {}
        text = prompts.turn_prefix(self.home, self.chat, loaded_files=loaded)
        self.assertIn("字" * 2049, text)
        self.assertEqual(loaded, {shared: 2049, own: 2048})
        # Task checks only its own notes, regardless of shared file lengths.
        task_own = cfg.agent_file(self.home, self.task["id"])
        cfg.write_text(task_own, "t" * 2050)
        loaded = {}
        prompts.turn_prefix(self.home, self.task, loaded_files=loaded)
        self.assertEqual(loaded, {task_own: 2050})

    def test_unloaded_files_are_excluded_from_length_checks(self):
        shared = self.shared_directory / "CHAT_PREFIX.md"
        for content in (None, b" " * 5000, b"\xff" * 5000):
            with self.subTest(content=content[:1] if content else None):
                if content is not None:
                    shared.write_bytes(content)
                loaded = {}
                prompts.turn_prefix(self.home, self.chat, loaded_files=loaded)
                self.assertEqual(loaded, {})
        shared.write_text("x" * 5000)
        plugin_registry.set_plugin_enabled(self.home, "probe", False)
        cfg.write_json(self.home / "plugins/external/extra/plugin.json",
                       {"kind": "external", "cli": ["unused"]})
        cfg.write_text(self.home / "shared/plugins/extra/CHAT_PREFIX.md", "x" * 5000)
        loaded = {}
        prompts.turn_prefix(self.home, self.chat, loaded_files=loaded)
        self.assertEqual(loaded, {})

    def test_task_prefix_commands_are_rejected_and_existing_file_is_preserved(self):
        path = self.directory / "TASK_PREFIX.md"
        path.write_text("LEGACY USER NOTES")
        for operation in ("prefix-read", "prefix-write"):
            with self.assertRaisesRegex(plugin_registry.PluginError, "chat"):
                plugins.run_cli(self.home, "probe", [operation, "task"],
                                stdin_text=json.dumps({"expectedSha256": None, "content": "NEW"}))
        plugins.init_plugin(self.home, plugin_registry.get_plugin(self.home, "probe"))
        self.assertEqual(path.read_text(), "LEGACY USER NOTES")
        text = prompts.turn_prefix(self.home, self.task)
        self.assertNotIn("LEGACY USER NOTES", text)

    def test_missing_empty_disabled_external_and_invalid_files(self):
        for value in (None, b" \n"):
            if value is not None:
                (self.shared_directory / "CHAT_PREFIX.md").write_bytes(value)
            parts = plugins.turn_prefix_contributions(self.home, self.chat, "chat")
            self.assertEqual(parts, [])
        (self.shared_directory / "CHAT_PREFIX.md").write_bytes(b"\xffPRIVATE_ERROR")
        parts = plugins.turn_prefix_contributions(self.home, self.chat, "chat")
        self.assertIn("plugin_context_unavailable", parts[0])
        self.assertNotIn("PRIVATE_ERROR", parts[0])
        plugin_registry.set_plugin_enabled(self.home, "probe", False)
        self.assertEqual(plugins.turn_prefix_contributions(self.home, self.chat, "chat"), [])
        external = self.home / "plugins/external/extra"
        cfg.write_json(external / "plugin.json", {"kind": "external", "cli": ["unused"]})
        (external / "CHAT_PREFIX.md").write_text("EXTERNAL")
        cfg.write_text(self.home / "shared/plugins/extra/CHAT_PREFIX.md", "EXTERNAL")
        self.assertNotIn("EXTERNAL", prompts.turn_prefix(self.home, self.chat))

    def test_system_is_stable_across_registry_and_shared_file_changes(self):
        before = prompts.system_prompt(self.home)
        plugin_registry.set_plugin_enabled(self.home, "probe", False)
        (self.shared_directory / "CHAT_PREFIX.md").write_text("DYNAMIC STATE")
        self.assertEqual(before, prompts.system_prompt(self.home))
        self.assertIn("multi-freehand plugin persona --help", before)
        (self.directory / "plugin.json").write_text("invalid manifest")
        self.assertEqual(before, prompts.system_prompt(self.home))

    def test_mcp_instructions_are_shared_in_system_not_turn_prefixes(self):
        before = prompts.system_prompt(self.home)
        prefixes = [prompts.turn_prefix(self.home, record) for record in (self.chat, self.task)]
        self.assertNotIn("## MCP servers", before)
        cfg.write_config(self.home, {"mcp_servers": {"dynamic": {"command": "unused"}}})
        system = prompts.system_prompt(self.home)
        self.assertIn("## MCP servers", system)
        self.assertIn("- dynamic", system)
        self.assertIn("multi-freehand mcp tools <server>", system)
        self.assertEqual(system.count("## MCP servers"), 1)
        self.assertEqual(prefixes, [prompts.turn_prefix(self.home, record)
                                   for record in (self.chat, self.task)])
        cfg.write_config(self.home, {"mcp_servers": {}})
        self.assertEqual(prompts.system_prompt(self.home), before)

    def test_files_are_loaded_in_plugin_id_order(self):
        for name in ("z-last", "a-first"):
            directory = self.home / "plugins/internal" / name
            cfg.write_json(directory / "plugin.json", {"kind": "internal", "cli": ["unused"]})
            cfg.write_text(self.home / "shared/plugins" / name / "CHAT_PREFIX.md", name)
        parts = plugins.turn_prefix_contributions(self.home, self.chat, "chat")
        self.assertEqual(parts, ["a-first", "z-last"])

    def test_initialize_copies_plugin_template_only_when_file_is_missing(self):
        persona = self.home / "plugins/internal/persona"
        cfg.write_json(persona / "plugin.json", {"kind": "internal", "cli": ["unused"]})
        cfg.write_json(persona / "state/state.json", {
            "profile": {"name": "旧名字", "voice": "旧语气", "traits": ["可靠"]},
            "feelings": [{"text": "PRIVATE FEELING"}],
            "learning": [{"text": "PRIVATE TRIAL", "status": "trial"}],
        })
        original_state = (persona / "state/state.json").read_bytes()
        cfg.write_text(persona / "state/.prefix-files-initialized", "1\n")
        template = (plugins.BUNDLED_PLUGINS_ROOT / "internal/persona/CHAT_PREFIX.md").read_bytes()
        plugins.install_bundled(self.home)
        self.assertEqual(list((self.home / "plugins").rglob("TASK_PREFIX.md")), [])
        path = self.home / "shared/plugins/persona/CHAT_PREFIX.md"
        self.assertEqual(path.read_bytes(), template)
        self.assertEqual((persona / "state/state.json").read_bytes(), original_state)
        path.write_text("USER EDIT")
        edited_mtime = path.stat().st_mtime_ns
        plugins.install_bundled(self.home)
        self.assertEqual(path.read_text(), "USER EDIT")
        self.assertEqual(path.stat().st_mtime_ns, edited_mtime)
        path.write_text("")
        plugins.install_bundled(self.home)
        self.assertEqual(path.read_text(), "")
        path.unlink()
        prompts.turn_prefix(self.home, self.chat)
        self.assertFalse(path.exists())
        plugins.install_bundled(self.home)
        self.assertEqual(path.read_bytes(), template)
        self.assertEqual((self.home / "shared/plugins/memory/CHAT_PREFIX.md").read_text().strip(), "")

    def run_web_once(self):
        with mock.patch.object(services, "shutdown_event"), \
                mock.patch.object(services, "RuntimeController") as controller, \
                mock.patch.object(services.viewer, "start_viewer") as start_viewer, \
                mock.patch.object(services, "print"), \
                mock.patch.object(plugins, "_init_hook", side_effect=AssertionError("Web must not run hooks")), \
                mock.patch.object(plugin_registry, "prepare_dependencies",
                                  side_effect=AssertionError("Web must not install dependencies")):
            controller.return_value.url = "http://127.0.0.1:4319"
            controller.return_value.status.return_value = "stopped"
            services.run_web(self.home, 8812, 4319)
            start_viewer.assert_called_once()

    def test_web_start_initializes_missing_shared_persona_from_template(self):
        persona = self.home / "plugins/internal/persona"
        cfg.write_json(persona / "plugin.json", {"kind": "internal", "cli": ["unused"]})
        path = self.home / "shared/plugins/persona/CHAT_PREFIX.md"
        self.run_web_once()
        template = (plugins.BUNDLED_PLUGINS_ROOT / "internal/persona/CHAT_PREFIX.md").read_text()
        self.assertEqual(path.read_text(), template)
        self.assertIn("名字：小鱼", prompts.turn_prefix(self.home, self.chat))

    def test_web_start_preserves_shared_edits_and_empty_files(self):
        legacy = self.directory / "CHAT_PREFIX.md"
        legacy.write_text("LEGACY PERSONA")
        shared = self.shared_directory / "CHAT_PREFIX.md"
        self.run_web_once()
        self.assertEqual(shared.read_text(), "LEGACY PERSONA")
        for text in ("USER EDIT", ""):
            shared.write_text(text)
            modified_at = shared.stat().st_mtime_ns
            self.run_web_once()
            self.assertEqual(shared.read_text(), text)
            self.assertEqual(shared.stat().st_mtime_ns, modified_at)

    def test_web_start_skips_disabled_and_external_plugin_templates(self):
        for name, kind, enabled in (("disabled", "internal", False), ("external", "external", True)):
            directory = self.home / "plugins" / kind / name
            cfg.write_json(directory / "plugin.json", {
                "kind": kind, "enabled": enabled, "cli": ["unused"],
            })
            cfg.write_text(directory / "CHAT_PREFIX.md", "DO NOT INITIALIZE")
        self.run_web_once()
        for name in ("disabled", "external", "probe"):
            self.assertFalse((self.home / "shared/plugins" / name / "CHAT_PREFIX.md").exists())

    def test_template_updates_do_not_replace_agent_owned_content(self):
        root = self.home / "templates"
        template = root / "internal/probe/CHAT_PREFIX.md"
        cfg.write_text(template, "DEFAULT V1")
        plugin = plugin_registry.get_plugin(self.home, "probe")
        path = self.shared_directory / "CHAT_PREFIX.md"
        with mock.patch.object(plugins, "BUNDLED_PLUGINS_ROOT", root):
            plugins.init_plugin(self.home, plugin)
            self.assertEqual(path.read_text(), "DEFAULT V1")
            path.write_text("AGENT EDIT")
            template.write_text("DEFAULT V2")
            plugins.init_plugin(self.home, plugin)
            self.assertEqual(path.read_text(), "AGENT EDIT")
            path.write_text("")
            plugins.init_plugin(self.home, plugin)
            self.assertEqual(path.read_text(), "")
            path.unlink()
            plugins.init_plugin(self.home, plugin)
            self.assertEqual(path.read_text(), "DEFAULT V2")

    def test_no_template_does_not_invent_a_shared_file(self):
        plugins.init_plugin(self.home, plugin_registry.get_plugin(self.home, "probe"))
        self.assertFalse((self.shared_directory / "CHAT_PREFIX.md").exists())

    def test_initialize_preserves_legacy_edits_but_shared_file_takes_precedence(self):
        plugin = plugin_registry.get_plugin(self.home, "probe")
        legacy = self.directory / "CHAT_PREFIX.md"
        path = self.shared_directory / "CHAT_PREFIX.md"
        for content in ("LEGACY EDITS\r\n", ""):
            with self.subTest(content=content):
                path.unlink(missing_ok=True)
                legacy.write_bytes(content.encode("utf-8"))
                original = legacy.read_bytes()
                plugins.init_plugin(self.home, plugin)
                self.assertEqual(path.read_bytes(), original)
                self.assertEqual(legacy.read_bytes(), original)
        path.write_text("SHARED EDITS")
        modified_at = path.stat().st_mtime_ns
        legacy.write_text("UPDATED PLUGIN TEMPLATE")
        plugins.init_plugin(self.home, plugin)
        self.assertEqual(path.read_text(), "SHARED EDITS")
        self.assertEqual(path.stat().st_mtime_ns, modified_at)
        text = prompts.turn_prefix(self.home, self.chat)
        self.assertIn("SHARED EDITS", text)
        self.assertNotIn("UPDATED PLUGIN TEMPLATE", text)
        path.unlink()
        self.assertNotIn("UPDATED PLUGIN TEMPLATE", prompts.turn_prefix(self.home, self.chat))
        self.assertFalse(path.exists())

    def test_compare_and_swap_conflict_empty_and_cli_entrypoint(self):
        read = lambda: json.loads(plugins.run_cli(self.home, "probe", ["prefix-read", "chat"]))
        initial = read()
        self.assertIsNone(initial["sha256"])
        payload = {"expectedSha256": initial["sha256"], "content": "FIRST"}
        args = ["prefix-write", "chat"]
        updated = json.loads(plugins.run_cli(self.home, "probe", args, stdin_text=json.dumps(payload)))
        self.assertEqual((self.shared_directory / "CHAT_PREFIX.md").read_text(), "FIRST")
        self.assertFalse((self.directory / "CHAT_PREFIX.md").exists())
        with self.assertRaisesRegex(plugin_registry.PluginError, "conflict"):
            plugins.run_cli(self.home, "probe", args, stdin_text=json.dumps(payload))
        self.assertEqual(read()["content"], "FIRST")
        with self.assertRaises(plugin_registry.PluginError):
            plugins.run_cli(self.home, "probe", args, stdin_text='{"content":"INVALID"}')
        result = subprocess.run(
            [sys.executable, "-m", "multi_freehand", "--home", str(self.home),
             "plugin", "probe", "prefix-write", "chat"],
            input=json.dumps({"expectedSha256": updated["sha256"], "content": ""}),
            capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(read()["content"], "")
        self.assertEqual(read()["sha256"], hashlib.sha256(b"").hexdigest())

    def test_two_process_writers_cannot_overwrite_same_revision(self):
        payload = json.dumps({"expectedSha256": None, "content": "WINNER"})
        command = [sys.executable, "-m", "multi_freehand", "--home", str(self.home),
                   "plugin", "probe", "prefix-write", "chat"]
        processes = [subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE, text=True) for _ in range(2)]
        for process in processes:
            process.stdin.write(payload)
            process.stdin.close()
            process.stdin = None
        results = [process.communicate(timeout=10) for process in processes]
        self.assertEqual(sorted(process.returncode for process in processes), [0, 1], results)
        self.assertTrue(any("conflict" in stderr for _, stderr in results))
