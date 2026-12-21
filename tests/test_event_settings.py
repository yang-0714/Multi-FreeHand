import tempfile
import unittest
from pathlib import Path

from multi_freehand.runtime import config as cfg, instance_api


class EventSettingsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)

    def test_only_retention_is_exposed_and_saved(self):
        self.assertEqual(cfg.plugin_event_settings({}), {"retain": 10000})
        result = instance_api.update_runtime_settings(
            self.home, {"pluginEvents": {"retain": 4}})
        self.assertEqual(result["pluginEvents"], {"retain": 4})
        self.assertEqual(cfg.read_config(self.home)["pluginEvents"], {"retain": 4})

    def test_legacy_per_wake_is_ignored_in_config_and_updates(self):
        cfg.write_config(self.home, {"pluginEvents": {"retain": 50, "perWake": 3}})
        self.assertEqual(cfg.plugin_event_settings(cfg.read_config(self.home)), {"retain": 50})
        result = instance_api.update_runtime_settings(
            self.home, {"pluginEvents": {"retain": 20, "perWake": 5}})
        self.assertEqual(result["pluginEvents"], {"retain": 20})
        self.assertEqual(cfg.read_config(self.home)["pluginEvents"], {"retain": 20})

    def test_retention_and_unknown_settings_are_validated(self):
        for patch in ({"retain": 0}, {"retain": -1}, {"retain": True},
                      {"retain": 1.5}, {"retain": "3"}, {"unknown": 3}, []):
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                instance_api.update_runtime_settings(self.home, {"pluginEvents": patch})
