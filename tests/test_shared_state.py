import tempfile
import unittest
from pathlib import Path

from multi_freehand.runtime import config as cfg, prompts


class SharedStateTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        cfg.ensure_layout(self.home)

    def test_layout_creates_shared_current_and_memory_dir_without_overwriting(self):
        current = cfg.shared_current_path(self.home)
        self.assertTrue(current.is_file())
        template = (Path(prompts.__file__).with_name("current_template.md")).read_text(encoding="utf-8")
        self.assertEqual(current.read_text(encoding="utf-8"), template)
        self.assertFalse((cfg.shared_dir(self.home) / "behavior").exists())
        self.assertTrue(cfg.shared_skill_dir(self.home).is_dir())
        self.assertTrue(cfg.shared_script_dir(self.home).is_dir())
        self.assertFalse((self.home / "memory").exists())
        self.assertFalse((self.home / "shared").exists())

        current.write_text("CUSTOM STATE")
        cfg.ensure_layout(self.home)
        self.assertEqual(current.read_text(), "CUSTOM STATE")
        current.write_text("")
        cfg.ensure_layout(self.home)
        self.assertEqual(current.read_text(), "")

    def test_channel_procedures_are_installed_on_demand_not_in_model_prefix(self):
        guide = cfg.shared_skill_dir(self.home) / "channel-delivery" / "SKILL.md"
        text = guide.read_text(encoding="utf-8")
        for term in ("conversation_id", "peer | sender | mode", "delivery=none",
                     "states/<chat-id>/messages.jsonl", "1 小时", "24 小时"):
            self.assertIn(term, text)
        prefix = prompts.turn_prefix(self.home, {"id": "chat-local", "kind": "chat",
                                                 "channel": "local", "account": "main"})
        self.assertIn("channel:local:main", prefix)
        self.assertIn("agents/shared/skills/channel-delivery/SKILL.md", prefix)
        self.assertNotIn("conversation_id", prefix)
        self.assertNotIn("## Other Chats", prefix)


if __name__ == "__main__":
    unittest.main()
