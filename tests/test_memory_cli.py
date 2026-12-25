import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

from multi_freehand.runtime import config, memory
from multi_freehand.runtime.control import control_server


class MemoryCliTests(unittest.TestCase):
    def test_search_returns_only_explicitly_stored_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            config.write_config(home, {"memory": {"enabled": False}})
            skill = home / "agents/shared/skills/delivery/SKILL.md"
            skill.parent.mkdir(parents=True)
            skill.write_text("# Delivery\n\n## Receipts\nsent=unknown means delivery is unconfirmed.\n")
            for name in ("chat-a", "chat-b"):
                notes = home / "agents" / name / "current.md"
                notes.parent.mkdir()
                notes.write_text(f"{name}: sent=unknown\n")
            server = control_server(SimpleNamespace(home=home), "127.0.0.1", 0, "test")
            thread = threading.Thread(target=server.serve_forever)
            thread.start()

            def cli(op, arg):
                env = {**os.environ, "MULTI_FREEHAND_URL": f"http://127.0.0.1:{server.server_port}"}
                cmd = [sys.executable, "-m", "multi_freehand", "memory", op, arg]
                return json.loads(subprocess.check_output(cmd, env=env, text=True))

            def encode(texts):
                return np.asarray([[1., 0.] if ("Receipts" in s or s == "有没有送达") else [0., 1.]
                                   for s in texts], dtype="float32")
            try:
                with patch.object(memory, "plugin_encoder", return_value=encode):
                    self.assertEqual(cli("search", "sent=unknown")["matches"], [])
                    original = skill.read_text()
                    self.assertEqual(cli("store", original), {"inserted": 1})
                    cli("store", "按作者核对书籍")
                    skill.unlink()
                    matches = cli("search", "有没有送达")["matches"]
                    self.assertEqual([m["text"] for m in matches], [original, "按作者核对书籍"])
                    self.assertGreater(matches[0]["similarity"], matches[1]["similarity"])
            finally:
                server.shutdown()
                thread.join()
                server.server_close()

    def test_shared_skill_survives_reinitialization(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            config.ensure_layout(home)
            guide = home / "agents/shared/skills/memory/SKILL.md"
            self.assertIn("\nname: memory\n", guide.read_text())
            self.assertIn("multi-freehand memory add", guide.read_text())
            guide.write_text("instance edition")
            config.ensure_layout(home)
            self.assertEqual(guide.read_text(), "instance edition")

    def test_add_then_query_without_a_turn(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            router = SimpleNamespace(home=home)
            server = control_server(router, "127.0.0.1", 0, "test")
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            env = {**os.environ, "MULTI_FREEHAND_HOME": tmp,
                   "MULTI_FREEHAND_URL": f"http://127.0.0.1:{server.server_port}"}

            def cli(*args):
                return subprocess.run([sys.executable, "-m", "multi_freehand", "memory", *args],
                                      env=env, text=True, capture_output=True)

            def encode(texts):
                return np.asarray([[0., 1.] if t == "解码图片" else [1., 0.] for t in texts], dtype="float32")

            try:
                with patch.object(memory, "plugin_encoder", return_value=encode):
                    self.assertNotEqual(cli("add", "定位图片", " ", "解码图片").returncode, 0)
                    added = cli("add", "定位图片", "拿到图片", "解码图片")
                    self.assertEqual(added.returncode, 0, added.stderr)
                    self.assertEqual(json.loads(added.stdout)["inserted"], 1)
                    result = cli("query", "定位图片", "拿到图片")
                    self.assertEqual(json.loads(result.stdout)["paths"], ["解码图片"])
                    config.write_config(home, {"memory": {"enabled": False}})
                    self.assertNotEqual(cli("add", "A", "B", "C").returncode, 0)
                    self.assertNotEqual(cli("query", "A", "B").returncode, 0)
            finally:
                server.shutdown()
                thread.join()
                server.server_close()
