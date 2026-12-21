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
import threading
import time
import unittest
from unittest.mock import Mock, patch

from multi_freehand.runtime.instance import RuntimeController

REPO = Path(__file__).resolve().parents[1]


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class LauncherShellTests(unittest.TestCase):
    def test_start_passes_quiet_environment_without_changing_config(self):
        from multi_freehand.runtime import config as cfg
        from multi_freehand.runtime.agent import Agent

        launch = runpy.run_path(str(REPO / "plugins/backend/abox/start.py"))["launch"]
        for running in (False, True):
            with self.subTest(running=running), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                home = root / "home"
                (home / "plugins").mkdir(parents=True)
                original = {
                    "model": "keep-model",
                    "workdir": str(home / "workspace"),
                    "shell_environment_policy": {
                        "exclude": ["PRIVATE_*"], "set": {"CUSTOM": "kept"},
                    },
                }
                cfg.write_config(home, original)
                original_bytes = cfg.config_path(home).read_bytes()
                original_environment = dict(os.environ)
                runtime = Mock(home=home, url="http://127.0.0.1:4318")
                runtime.status.return_value = "running" if running else "stopped"
                runtime._health.return_value = {"pid": 123}

                def check_environment(*, detached, env):
                    self.assertTrue(detached)
                    self.assertEqual(cfg.config_path(home).read_bytes(), original_bytes)
                    self.assertEqual(env, {**original_environment,
                                          "ABOX_INIT": "1", "ABOX_NO_UPDATE_CHECK": "1"})

                runtime.start.side_effect = check_environment
                with patch.dict(launch.__globals__, controller=Mock(return_value=runtime)):
                    result = launch(root)
                    self.assertEqual(cfg.config_path(home).read_bytes(), original_bytes)
                    self.assertEqual(dict(os.environ), original_environment)
                    mtime = cfg.config_path(home).stat().st_mtime_ns
                    runtime.status.return_value = "running"
                    launch(root)
                    self.assertEqual(cfg.config_path(home).stat().st_mtime_ns, mtime)
                self.assertEqual(result["state"], "already-running" if running else "running")
                if running:
                    runtime.start.assert_not_called()
                else:
                    runtime.start.assert_called_once()
                    session = home / "session"
                    agent = Agent(session)
                    cfg.ensure_session_config(home, session)
                    agent.load_config()
                    with patch.dict(os.environ, runtime.start.call_args.kwargs["env"], clear=True):
                        output = agent.tool_bash({
                            "command": 'printf "%s|%s|%s\\n" "$ABOX_INIT" "$ABOX_NO_UPDATE_CHECK" "$CUSTOM"; '
                                       'printf command-warning >&2; exit 7',
                        }, 1)
                    self.assertIn("1|1|kept", output)
                    self.assertIn("command-warning", output)
                    self.assertIn("exit 7", output)

    def test_start_does_not_create_persistent_shell_policy(self):
        from multi_freehand.runtime import config as cfg

        launch = runpy.run_path(str(REPO / "plugins/backend/abox/start.py"))["launch"]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            home = root / "home"
            (home / "plugins").mkdir(parents=True)
            runtime = Mock(home=home, url="http://127.0.0.1:4318")
            runtime.status.return_value = "stopped"
            runtime._health.return_value = {"pid": 123}
            with patch.dict(launch.__globals__, controller=Mock(return_value=runtime)):
                launch(root)
            saved = cfg.read_config(home)
            self.assertEqual(saved["model_adapter"], "abox")
            self.assertNotIn("shell_environment_policy", saved)
            env = runtime.start.call_args.kwargs["env"]
            self.assertEqual(env["ABOX_INIT"], "1")
            self.assertEqual(env["ABOX_NO_UPDATE_CHECK"], "1")

    def test_controller_passes_environment_only_to_spawned_process(self):
        for env in (None, {"PATH": os.environ["PATH"], "ABOX_INIT": "1", "ABOX_NO_UPDATE_CHECK": "1"}):
            with self.subTest(env=env), tempfile.TemporaryDirectory() as directory:
                runtime = RuntimeController(Path(directory), 4318)
                original = dict(os.environ)
                with patch.object(runtime, "_health", side_effect=[None, {"ok": True}]), \
                        patch("multi_freehand.runtime.instance.subprocess.Popen") as popen, \
                        patch("multi_freehand.runtime.instance.threading.Thread"):
                    if env is None:
                        self.assertEqual(runtime.start(detached=True), "running")
                    else:
                        self.assertEqual(runtime.start(detached=True, env=env), "running")
                self.assertEqual(popen.call_args.kwargs.get("env"), env)
                self.assertEqual(dict(os.environ), original)


class BridgePoolTests(unittest.TestCase):
    def setUp(self):
        self.backend = runpy.run_path(str(REPO / "plugins/backend/abox/backend.py"))
        self.Session = self.backend["Session"]

    def session(self):
        session = self.Session.__new__(self.Session)
        session.gateway = Mock(hostname="gateway.invalid", port=443)
        session.idle = []
        session.lock = threading.Lock()
        session.closed = False
        return session

    def test_usable_idle_connection_rejects_eof_closing_and_expired_sockets(self):
        left, right = socket.socketpair()
        try:
            conn = Mock(sock=left, close_connection=False)
            now = time.monotonic()
            self.assertTrue(self.Session._usable_idle_connection(conn, now, now + 1))
            self.assertFalse(self.Session._usable_idle_connection(
                conn, now - self.backend["IDLE_CONNECTION_TTL"] - 1, now))
            conn.close_connection = True
            self.assertFalse(self.Session._usable_idle_connection(conn, now, now + 1))
            conn.close_connection = False
            right.close()
            self.assertFalse(self.Session._usable_idle_connection(conn, now, now + 1))
        finally:
            left.close()
            right.close()

    def test_take_connection_drops_stale_idle_socket_and_opens_fresh_one(self):
        session = self.session()
        left, right = socket.socketpair()
        right.close()
        stale = Mock(sock=left, close_connection=False)
        fresh = Mock()
        session.idle = [(time.monotonic(), stale)]
        with patch.object(http.client, "HTTPSConnection", return_value=fresh) as ctor:
            self.assertIs(session._take_connection(5), fresh)
        stale.close.assert_called_once()
        ctor.assert_called_once_with("gateway.invalid", 443, timeout=5)
        left.close()

    def test_call_pools_live_connection_and_close_handles_pool_entries(self):
        session = self.session()
        session.prefix = "/box/_p/work/session"
        session.key = "session-key"
        session.token_file = Mock()
        session.token_file.read_text.return_value = "token"
        left, right = socket.socketpair()
        conn = Mock(sock=left, close_connection=False)
        response = Mock(status=200)
        response.getheader.return_value = "1"
        response.read.return_value = b'{"ok": true}'
        conn.getresponse.return_value = response
        try:
            with patch.object(http.client, "HTTPSConnection", return_value=conn):
                self.assertEqual(session.call("/rpc", {"method": "GET"}, 5), {"ok": True})
            self.assertEqual(len(session.idle), 1)
            self.assertIs(session.idle[0][1], conn)
            session.close()
            conn.close.assert_called_once()
            self.assertEqual(session.idle, [])
        finally:
            left.close()
            right.close()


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
            # This exercises local lifecycle, without downloading channel SDKs.
            from multi_freehand.runtime import config, plugins, plugin_registry
            home = Path(root) / "home"
            config.ensure_layout(home)
            plugins.install_bundled(home)
            for plugin in plugin_registry.list_plugins(home):
                if plugin["dependencies"]:
                    plugin_registry.set_plugin_enabled(home, plugin["id"], False)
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
                status, started = call("POST", "/api/instance/start")
                self.assertEqual(status, 200, started)
                self.assertEqual(started["state"], "running")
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
