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
        self.assertTrue(cfg.shared_memory_dir(self.home).is_dir())
        self.assertTrue(cfg.shared_behavior_dir(self.home).is_dir())
        behavior_module = cfg.shared_behavior_dir(self.home) / "behavior_features.py"
        self.assertTrue(behavior_module.is_file())
        template = behavior_module.read_text(encoding="utf-8")
        self.assertIn("expect_behavior", template)
        self.assertIn("@behavior.bind", template)
        behavior_module.write_text("# custom behavior module\n", encoding="utf-8")
        cfg.ensure_layout(self.home)
        self.assertEqual(behavior_module.read_text(encoding="utf-8"), "# custom behavior module\n")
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


if __name__ == "__main__":
    unittest.main()
