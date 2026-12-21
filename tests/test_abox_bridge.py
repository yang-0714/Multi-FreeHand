import hashlib
import http.client
import json
import os
from pathlib import Path
import runpy
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from multi_freehand.runtime.instance import RuntimeController

REPO = Path(__file__).resolve().parents[1]


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class BridgeTests(unittest.TestCase):
    def test_lost_reply_reconnects_for_reads_but_never_replays_writes(self):
        request = runpy.run_path(str(REPO / "plugins/backend/abox/backend.py"))["request"]
        ns = request.__globals__
        cfg = dict(box="dev/test", instanceRoot="/instance", repoPath="/repo")
        for method, path in (("GET", "/api/workbench"), ("POST", "/api/instance/start"),
                             ("POST", "/api/instance/stop"), ("POST", "/api/chat"),
                             ("PUT", "/api/settings/runtime"), ("DELETE", "/api/conversations/example")):
            with self.subTest(method=method, path=path):
                lost, fresh = Mock(), Mock()
                lost.call.side_effect = ns["BridgeUnavailable"]("lost after dispatch")
                fresh.call.return_value = {"ok": True}
                with patch.dict(ns, _current=lost, session_for=Mock(side_effect=[lost, fresh])):
                    if method == "GET":
                        self.assertEqual(request(cfg, method, path, None), {"ok": True})
                        fresh.call.assert_called_once()
                    else:
                        with self.assertRaisesRegex(RuntimeError, "outcome unknown"):
                            request(cfg, method, path, {})
                        fresh.call.assert_not_called()
                    lost.call.assert_called_once()
                    lost.close.assert_called_once()

    def test_bridge_reuses_connection_and_exit_leaves_runtime_running(self):
        with tempfile.TemporaryDirectory() as root:
            runtime = RuntimeController(Path(root) / "home", free_port())
            port = free_port()
            proc = subprocess.Popen(
                [sys.executable, "plugins/backend/abox/bridge.py", "--serve", root, str(runtime.port),
                 hashlib.sha256(b"test-key").hexdigest()],
                env={**os.environ, "WSH_PORT": str(port), "PYTHONPATH": str(REPO)}, cwd=REPO,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
            def call(method, path, key="test-key"):
                conn.request("POST", "/rpc", json.dumps(dict(method=method, path=path, body=None, sessionKey=key)))
                response = conn.getresponse()
                return response.status, json.loads(response.read())
            try:
                for _ in range(100):
                    if proc.poll() is not None:
                        self.fail(proc.stderr.read().decode())
                    try:
                        conn.connect()
                        break
                    except ConnectionRefusedError:
                        time.sleep(.025)
                self.assertEqual(call("POST", "/api/instance/start", "wrong")[0], 403)
                self.assertEqual(runtime.status(), "stopped")
                self.assertEqual(call("POST", "/api/instance/start")[1]["state"], "running")
                sock = conn.sock
                self.assertEqual(call("GET", "/api/pet/status")[1]["state"], "running")
                self.assertIsNotNone(sock)
                self.assertIs(conn.sock, sock)
                self.assertEqual(call("POST", "/api/instance/stop")[1]["state"], "stopped")
                self.assertEqual(call("POST", "/api/instance/start")[1]["state"], "running")
                proc.terminate()
                proc.wait(timeout=5)
                self.assertEqual(runtime.status(), "running")
            finally:
                conn.close()
                proc.kill()
                proc.wait(timeout=5)
                proc.stderr.close()
                runtime.stop()
