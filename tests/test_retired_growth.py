import sys
import tempfile
import unittest
from pathlib import Path

from multi_freehand.runtime import config as cfg, plugin_registry, plugins


class RetiredGrowthTests(unittest.TestCase):
    def test_new_install_has_no_growth_and_keeps_other_internal_plugins(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root)
            plugins.install_bundled(home)
            ids = {p["id"] for p in plugin_registry.list_plugins(home)}
            self.assertNotIn("growth", ids)
            self.assertTrue({"memory", "persona", "social"} <= ids)
            self.assertFalse((home / "plugins/internal/growth").exists())
            self.assertFalse((plugins.BUNDLED_PLUGINS_ROOT / "internal/growth/plugin.json").exists())

    def test_installed_legacy_growth_cannot_inject_context_or_run(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root)
            legacy = home / "plugins/internal/growth"
            legacy.mkdir(parents=True)
            script = legacy / "cli.py"
            script.write_text("from pathlib import Path\nPath('executed').touch()\nprint('growth cue')\n")
            cfg.write_json(legacy / "plugin.json", {
                "kind": "internal", "cli": [sys.executable, str(script)],
                "chatTurnPrefix": [sys.executable, str(script)],
            })
            state = legacy / "state/state.json"
            cfg.write_json(state, {"checkpoint": {"status": "waiting"}})
            before = state.read_bytes()
            active = home / "plugins/internal/probe"
            cfg.write_json(active / "plugin.json", {
                "kind": "internal", "cli": [sys.executable, "-c", "print('active')"],
                "chatTurnPrefix": [sys.executable, "-c", "print('active cue')"],
            })
            cfg.write_text(home / "shared/plugins/probe/CHAT_PREFIX.md", "active cue")
            record = {"id": "chat-local-default", "kind": "chat"}
            self.assertEqual(plugins.turn_prefix_contributions(home, record, "chat"), ["active cue"])
            self.assertNotIn("growth", plugins.plugins_prompt(home))
            self.assertNotIn("growth", {p["id"] for p in plugin_registry.plugin_inventory(home)})
            with self.assertRaises(plugin_registry.PluginError):
                plugins.run_cli(home, "growth", ["inspect"])
            self.assertFalse((legacy / "executed").exists())
            self.assertEqual(state.read_bytes(), before)
