import json
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from multi_freehand.runtime.control import control_server
from multi_freehand.runtime.router import Router
from multi_freehand.runtime import config as cfg


class RuntimeApiTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.router = Router(self.home)
        self.addCleanup(self.router.close)
        self.server = control_server(self.router, "127.0.0.1", 0, "test")
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def api(self, path, method="GET", body=None):
        req = Request(self.url + path, method=method,
                      data=json.dumps(body).encode() if body is not None else None)
        with urlopen(req, timeout=5) as response:
            return json.load(response)

    def test_runtime_serves_workbench_pet_history_and_trace_without_web(self):
        conv = self.api("/api/conversations", "POST", {"title": "pet conversation"})["conversation"]
        workbench = self.api("/api/workbench")
        self.assertIn(conv["id"], [c["id"] for c in workbench["conversations"]])
        self.assertEqual(workbench["instance"]["state"], "running")
        self.assertEqual(self.api("/api/pet/status")["state"], "running")
        self.assertEqual(self.api("/api/pet/messages")["messages"], [])
        self.assertIn("snapshot", self.api("/api/snapshot"))
        self.api("/api/steps")
        self.api("/api/conversations/" + conv["id"], "PUT", {"title": "renamed"})
        self.api("/api/conversations/" + conv["id"], "DELETE")
        self.assertEqual(self.api("/api/workbench")["conversations"], [])
        for path in ("/", "/pet", "/api/pet/open", "/api/backends"):
            with self.assertRaises(HTTPError) as error:
                self.api(path)
            self.assertEqual(error.exception.code, 404)

    def test_instance_reads_do_not_wait_for_router_execution_lock(self):
        with self.router._lock:
            self.assertIn("snapshot", self.api("/api/snapshot"))
            self.assertEqual(self.api("/api/pet/messages")["messages"], [])

    def test_chat_and_pet_share_conversation_on_runtime(self):
        # No scheduler is started: inspect accepted deliveries without invoking a model.
        result = self.api("/api/chat", "POST", {"text": "hello from pet", "newConversation": True})
        conversation = result["conversationId"]
        workbench = self.api("/api/workbench?conversation=" + conversation)
        self.assertIn(conversation, [c["id"] for c in workbench["conversations"]])
        chat = cfg.find_chat(self.home, "local", "default")
        self.assertIsNotNone(chat)
        self.assertEqual(self.api("/api/pet/messages?conversation=" + conversation)["line"], chat["id"])
