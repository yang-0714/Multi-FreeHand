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
    def test_shared_ttl_renews_only_retrieved_content_and_used_edges(self):
        from multi_freehand.runtime import content_search
        from multi_freehand.runtime.memory_graph import Graph

        words = ["a", "b", "c", "unused", "ok", "1", "2", "3", "4", "5"]
        vectors = dict(zip(words, np.eye(len(words), dtype="float32")))
        encode = lambda texts: np.stack([vectors[t] for t in texts])
        day = 86400
        with tempfile.TemporaryDirectory() as tmp, patch.object(memory, "plugin_encoder", return_value=encode):
            home = Path(tmp)
            config.write_config(home, {"memory": {"ttl_days": 2}})
            g = Graph(home / "states/memory", encode)
            self.addCleanup(g.db.close)
            cfg = {**memory.DEFAULTS, "ttl_days": 2}
            with patch("time.time", return_value=0):
                g.insert([("a", "ok", "b"), ("b", "ok", "c"), ("unused", "ok", "c")])
                for word in ("1", "2", "3", "4", "5", "unused"):
                    content_search.store(home, word)
            with patch("time.time", return_value=2 * day):
                self.assertEqual(g.query("a", "ok", cfg), ["b → c"])
                hits = {r["text"] for r in content_search.search(home, "1")}
                self.assertEqual(len(hits), 5)
            with patch("time.time", return_value=3 * day):
                self.assertEqual(g.query("unused", "ok", cfg), [])
                self.assertEqual(g.query("b", "ok", cfg), ["c"])
                missed, = set(("1", "2", "3", "4", "5", "unused")) - hits
                self.assertEqual({r["text"] for r in content_search.search(home, missed)}, hits)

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

            def cli(op, *args):
                env = {**os.environ, "MULTI_FREEHAND_URL": f"http://127.0.0.1:{server.server_port}"}
                cmd = [sys.executable, "-m", "multi_freehand", "memory", op, *args]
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
                    cli("store", original)
                    cli("store", "旧条目的另一种写法")
                    cli("store", "新版口径")
                    self.assertEqual(cli("replace", "Receipts", "未命中"), {"replaced": 0})
                    self.assertEqual(cli("replace", original, "旧条目的另一种写法", "新版口径"), {"replaced": 3})
                    self.assertCountEqual([m["text"] for m in cli("search", "有没有送达")["matches"]],
                                          ["按作者核对书籍", "新版口径"])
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
                    for condition, outcome in [("拿到图片", "解码图片"), ("无需再处理", "finish")]:
                        self.assertEqual(cli("add", "定位图片", condition, outcome).returncode, 0)
                    config.write_config(home, {"memory": {"depth": 1}})
                    cases = cli("cases", "找出图像文件")
                    self.assertEqual(cases.returncode, 0, cases.stderr)
                    self.assertCountEqual([(m["input"], m["tool_result"], m["output"]) for m in json.loads(cases.stdout)["cases"]],
                                          [("定位图片", "拿到图片", "解码图片"), ("定位图片", "无需再处理", "finish")])
                    before = json.loads(cli("query", "定位图片", "拿到图片").stdout)
                    self.assertEqual(set(before["paths"]), {"解码图片", "finish"})
                    matches = json.loads(cli("patterns", "定位图片").stdout)["patterns"]
                    old, keep = matches
                    self.assertEqual((old["tool_result"], old["output"], old["samples"]),
                                     ("拿到图片", "解码图片", 2))
                    self.assertEqual(json.loads(cli("forget", str(old["id"])).stdout), {"deleted": 2})
                    self.assertEqual(json.loads(cli("forget", str(old["id"])).stdout), {"deleted": 0})
                    self.assertEqual(json.loads(cli("patterns", "定位图片").stdout)["patterns"], [keep])
                    self.assertEqual(json.loads(cli("query", "定位图片", "无需再处理").stdout)["paths"], ["finish"])
                    config.write_config(home, {"memory": {"enabled": False}})
                    self.assertNotEqual(cli("add", "A", "B", "C").returncode, 0)
                    self.assertNotEqual(cli("query", "A", "B").returncode, 0)
            finally:
                server.shutdown()
                thread.join()
                server.server_close()
