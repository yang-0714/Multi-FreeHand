import tempfile
import unittest
from pathlib import Path

from multi_freehand.runtime import config as cfg, plugin_registry, plugins, prompts


class SharedStateTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        cfg.ensure_layout(self.home)
        self.chat = {"id": "chat-local-a", "kind": "chat", "channel": "local", "account": "a"}
        self.other_chat = {**self.chat, "id": "chat-local-b"}
        self.task = {"id": "task-a", "kind": "task"}

    def test_layout_creates_shared_current_and_memory_dir_without_overwriting(self):
        current = cfg.shared_current_path(self.home)
        self.assertTrue(current.is_file())
        template = (Path(prompts.__file__).with_name("current_template.md")).read_text(encoding="utf-8")
        self.assertEqual(current.read_text(encoding="utf-8"), template)
        self.assertTrue(cfg.shared_memory_dir(self.home).is_dir())
        self.assertFalse((self.home / "memory").exists())
        self.assertFalse((self.home / "shared").exists())

        current.write_text("CUSTOM STATE")
        cfg.ensure_layout(self.home)
        self.assertEqual(current.read_text(), "CUSTOM STATE")
        current.write_text("")
        cfg.ensure_layout(self.home)
        self.assertEqual(current.read_text(), "")

    def test_chat_turn_prefix_reads_shared_current_but_task_does_not(self):
        shared = cfg.shared_current_path(self.home)
        shared.write_text("SHARED CHAT STATE\n", encoding="utf-8")
        cfg.write_text(cfg.agent_file(self.home, self.chat["id"]), "PRIVATE NOTES")
        loaded = {}
        text = prompts.turn_prefix(self.home, self.chat, loaded_files=loaded)
        other = prompts.turn_prefix(self.home, self.other_chat)
        task = prompts.turn_prefix(self.home, self.task)

        self.assertLess(text.index("## Other Chats"), text.index("SHARED CHAT STATE"))
        self.assertLess(text.index("SHARED CHAT STATE"), text.index("## Your AGENT.md"))
        self.assertIn(str(shared), text)
        self.assertIn("SHARED CHAT STATE", other)
        self.assertNotIn("PRIVATE NOTES", other)
        self.assertNotIn("SHARED CHAT STATE", task)
        self.assertEqual(loaded, {shared: len("SHARED CHAT STATE"), cfg.agent_file(self.home, self.chat["id"]): len("PRIVATE NOTES")})

        shared.write_text("NEW STATE")
        self.assertIn("NEW STATE", prompts.turn_prefix(self.home, self.chat))

    def test_missing_empty_and_invalid_shared_current(self):
        shared = cfg.shared_current_path(self.home)
        shared.unlink()
        loaded = {}
        self.assertNotIn("## Shared md", prompts.turn_prefix(self.home, self.chat, loaded_files=loaded))
        self.assertEqual(loaded, {})

        for value in (b"", b" \n"):
            shared.write_bytes(value)
            loaded = {}
            self.assertNotIn("## Shared md", prompts.turn_prefix(self.home, self.chat, loaded_files=loaded))
            self.assertEqual(loaded, {})

        shared.write_bytes(b"\xffPRIVATE_ERROR")
        loaded = {}
        text = prompts.turn_prefix(self.home, self.chat, loaded_files=loaded)
        self.assertIn("shared_current_unavailable", text)
        self.assertNotIn("PRIVATE_ERROR", text)
        self.assertEqual(loaded, {})

    def test_task_prefix_only_tracks_own_notes(self):
        shared = cfg.shared_current_path(self.home)
        shared.write_text("x" * 5000)
        own = cfg.agent_file(self.home, self.task["id"])
        cfg.write_text(own, "t" * 2050)
        loaded = {}
        text = prompts.turn_prefix(self.home, self.task, loaded_files=loaded)
        self.assertEqual(loaded, {own: 2050})
        self.assertNotIn("x" * 5000, text)

    def test_external_plugins_and_internal_plugins_do_not_contribute_shared_state(self):
        external = self.home / "plugins/channel/extra"
        cfg.write_json(external / "plugin.json", {"kind": "external", "cli": ["unused"]})
        (external / "CHAT_PREFIX.md").write_text("EXTERNAL")
        cfg.write_text(cfg.shared_current_path(self.home), "CURRENT")
        self.assertNotIn("EXTERNAL", prompts.turn_prefix(self.home, self.chat))
        plugins.install_bundled(self.home)
        ids = {p["id"] for p in plugin_registry.list_plugins(self.home)}
        self.assertTrue({"memory", "persona", "social"}.isdisjoint(ids))

    def test_system_prompt_uses_single_shared_paths_and_has_no_plugin_catalog(self):
        system = prompts.system_prompt(self.home)
        self.assertIn(
            "Shared editable files live in `agents/shared/`: `current.md` is shared short-term state; "
            "`memory/` holds shared long-term notes; use bash to read and write them as needed.",
            system,
        )
        self.assertNotIn("## Plugins", system)
        self.assertNotIn("CHAT_PREFIX", system)


if __name__ == "__main__":
    unittest.main()
