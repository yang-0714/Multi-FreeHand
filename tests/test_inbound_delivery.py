import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from multi_freehand.runtime import config as cfg, instance_api as viewer
from multi_freehand.runtime.router import Router


class InboundDeliveryTests(unittest.TestCase):
    def test_channel_defaults_and_explicit_overrides(self):
        with TemporaryDirectory() as root:
            router = Router(Path(root))
            try:
                with patch.object(router, "_ensure_channel_runtime"), \
                     patch.object(cfg, "find_chat", return_value={"id": "chat-test"}), \
                     patch.object(router, "_match_channel_expects", return_value=[]), \
                     patch.object(router, "send", return_value={"id": "delivery"}) as send:
                    for channel, explicit, expected in [
                        ("other", None, "queue"), ("local", None, "remind"),
                        ("other", "remind", "remind"), ("local", "queue", "queue"),
                        ("other", "steer", "steer"), ("local", "steer", "steer"),
                    ]:
                        with self.subTest(channel=channel, delivery=explicit):
                            router.receive_external(channel, "a", text="hello", delivery=explicit)
                            self.assertEqual(send.call_args.args[0]["delivery"], expected)
            finally:
                router.close()

    def test_history_exposes_delivery_id_for_exact_reconciliation(self):
        turn = {"id": "turn", "start_ms": 1000, "end_ms": 2000,
                "inputs": [{"id": "delivery-123", "source": "channel:local:a:viewer",
                            "message": {"text": "same text", "conversation_id": "c"}}]}
        with TemporaryDirectory() as root, \
             patch.object(viewer.viewertrace, "parse_turns", return_value=[turn]), \
             patch.object(viewer.viewertrace, "agent_running", return_value=False):
            rows = viewer.workbench_messages(Path(root), "chat", channel="local", account="a")
            self.assertEqual(rows[0].get("delivery_id"), "delivery-123")

    def test_pet_history_keeps_delivery_id(self):
        rows = [{"id": "turn:user:0", "delivery_id": "delivery-123", "role": "user",
                 "text": "hello", "status": "done", "conversation_id": "c"}]
        with TemporaryDirectory() as root, \
             patch.object(cfg, "find_chat", return_value={"id": "chat"}), \
             patch.object(viewer, "_collect_messages", return_value=rows), \
             patch.object(viewer, "_list_conversations", return_value=[{"id": "c"}]):
            result = viewer.pet_messages(Path(root), "a", "c")
            self.assertEqual(result["messages"][0].get("delivery_id"), "delivery-123")
