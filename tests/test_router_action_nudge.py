import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from multi_freehand.runtime.router import Router
from multi_freehand.runtime.worker import ROUTER_ACTION_NUDGE, Worker


class RouterActionNudgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.router = Router(self.home)
        self.chat = self.router.create_chat("local", "test")
        self.worker = Worker(self.router, self.chat)
        self.worker._turn_delivery_ids = []
        self.worker._turn_router_work = True
        self.worker._turn_tool_calls_start = 0

    def tearDown(self):
        self.router.close()
        self.tmp.cleanup()

    def test_router_text_gets_one_bounded_continuation(self):
        agent = SimpleNamespace(meta={"tool_calls": 0})
        self.assertEqual(self.worker._before_turn_end(agent, "status"), ROUTER_ACTION_NUDGE)
        self.assertIsNone(self.worker._before_turn_end(agent, "status"))

    def test_non_router_or_tool_turn_is_not_nudged(self):
        agent = SimpleNamespace(meta={"tool_calls": 1})
        self.assertIsNone(self.worker._before_turn_end(agent, "status"))
        self.worker._turn_router_work = False
        agent.meta["tool_calls"] = 0
        self.assertIsNone(self.worker._before_turn_end(agent, "status"))

    def test_empty_text_is_not_nudged(self):
        agent = SimpleNamespace(meta={"tool_calls": 0})
        self.assertIsNone(self.worker._before_turn_end(agent, ""))


if __name__ == "__main__":
    unittest.main()
