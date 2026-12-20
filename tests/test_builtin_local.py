import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest
from unittest.mock import patch

from multi_freehand.runtime import local_channel, plugin_registry, instance_api as viewer
from multi_freehand.runtime.router import Router


class BuiltinLocalTests(unittest.TestCase):
    def test_concurrent_local_delivery_records_one_reply(self):
        with TemporaryDirectory() as root:
            home = Path(root)
            ready = Barrier(2)
            def deliver(_):
                ready.wait(timeout=5)
                local_channel.deliver(home, {"id": "shared", "target": "channel:local:a",
                                             "message": {"text": "once"}})
            with ThreadPoolExecutor(2) as pool:
                list(pool.map(deliver, range(2)))
            self.assertEqual([r["id"] for r in local_channel.replies(home)], ["shared"])
            local_channel.clear(home, "a", "chat-local-a")
            self.assertEqual(local_channel.replies(home), [])

    def test_restart_after_write_before_confirmation_does_not_duplicate_reply(self):
        with TemporaryDirectory() as root:
            home = Path(root)
            first = Router(home)
            try:
                with patch.object(first, "channel_send_result", side_effect=SystemExit), self.assertRaises(SystemExit):
                    first.send({"source": "channel:local:test", "target": "channel:local:main",
                                "description": "reply", "message": {"text": "once"}, "timeout_s": 30})
            finally:
                first.close()
            second = Router(home)
            try:
                second.start()
                rows = viewer._chat_outbox_messages(home, "local", "main")
                self.assertEqual([r["text"] for r in rows], ["once"])
                state = json.loads((home / "runtime/pending-requests.json").read_text())
                self.assertEqual([r["stage"] for r in state["requests"]], ["sent"])
            finally:
                second.close()

    def test_only_runtime_replies_are_visible(self):
        with TemporaryDirectory() as root:
            home = Path(root)
            legacy = home / "plugins/external/local/state/outbox.jsonl"
            legacy.parent.mkdir(parents=True)
            old = {"target": "channel:local:main:viewer", "at": 1000, "text": "old"}
            legacy.write_text(json.dumps(old) + "\n")
            (legacy.parent.parent / "plugin.json").write_text("{}")
            router = Router(home)
            try:
                result = router.send({"source": "channel:local:test", "target": old["target"],
                                      "delivery": "queue", "description": "reply",
                                      "message": {"text": "new", "conversation_id": "second"}})
                self.assertIsNone(router.channel_take_ready("local", "main"))
                for _ in range(2):
                    rows = viewer._chat_outbox_messages(home, "local", "main")
                    self.assertEqual([r["text"] for r in rows], ["new"])
                    self.assertEqual(rows[0]["conversation_id"], "second")
                self.assertTrue(result["accepted"])
                self.assertIsNone(plugin_registry.get_plugin(home, "local"))
                self.assertEqual(json.loads(legacy.read_text()), old)
            finally:
                router.close()
