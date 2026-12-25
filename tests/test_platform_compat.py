"""Offline portability checks, also run natively by the three-OS CI matrix."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from multi_freehand.runtime import platform_compat as pc

ROOT = Path(__file__).resolve().parents[1]


class PlatformCompatTests(unittest.TestCase):
    def test_runtime_start_stop_with_worker_and_unicode_home(self):
        import socket
        from multi_freehand.runtime import config, plugins, plugin_registry
        from multi_freehand.runtime.instance import RuntimeController
        with tempfile.TemporaryDirectory(prefix="mfh lifecycle 中文 ") as tmp:
            home = Path(tmp)
            config.ensure_layout(home)
            plugins.install_bin_shims(home)
            for plugin in plugin_registry.list_plugins(home):
                if plugin["dependencies"]:
                    plugin_registry.set_plugin_enabled(home, plugin["id"], False)
            folder = home / "plugins/channel/probe"
            config.write_json(folder / "plugin.json",
                              {"kind": "external", "cli": ["python3", "worker.py"],
                               "storage": "../../_shared/storage.py"})
            (folder / "worker.py").write_text("import time\ntime.sleep(60)\n", encoding="utf-8")
            config.write_json(home / "states/plugins/probe/config.json", {"accounts": {"alice": {}}})
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            controller = RuntimeController(home, port)
            worker_pid = None
            try:
                self.assertEqual(controller.start(), "running")
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    from multi_freehand.runtime.channel_workers import read_channel_workers
                    workers = read_channel_workers(home / "runtime/channels.json")
                    worker_pid = workers.get("probe-alice", {}).get("pid")
                    if worker_pid:
                        break
                    time.sleep(0.05)
                self.assertIsNotNone(worker_pid)
                self.assertTrue(pc.pid_alive(worker_pid))
                self.assertEqual(controller.stop(), "stopped")
                self.assertFalse(pc.pid_alive(worker_pid))
                self.assertEqual(controller.status(), "stopped")
                self.assertEqual(controller.start(detached=True), "running")
                controller.close()
                self.assertEqual(controller.status(), "running")
                self.assertEqual(controller.stop(), "stopped")
            finally:
                controller.close()
                if worker_pid and pc.pid_alive(worker_pid):
                    pc.terminate_tree(worker_pid, force=True)

    def test_plugin_protocol_preserves_unicode_without_locale_override(self):
        from multi_freehand.runtime import config, plugins
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            folder = home / "plugins/channel/probe"
            config.write_json(folder / "plugin.json", {"kind": "external", "cli": ["python3", "cli.py"]})
            (folder / "cli.py").write_text(
                "import sys\nsys.stdout.write(sys.stdin.read())\n", encoding="utf-8")
            with patch.dict(os.environ, {"PYTHONIOENCODING": "ascii", "PYTHONUTF8": "0"}):
                self.assertEqual(plugins.run_cli(home, "probe", [], stdin_text="你好 & 世界"), "你好 & 世界")

    def test_installed_plugins_run_without_host_pythonpath(self):
        from multi_freehand.runtime import config, plugins
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            config.ensure_layout(home)
            plugins.install_bin_shims(home)
            env = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
            for path in sorted(list((ROOT / "plugins").glob("*/*/cli.py")) + list((ROOT / "plugins").glob("*/*/runtime.py"))):
                with self.subTest(plugin=path.parent.name):
                    result = subprocess.run([sys.executable, str(path), "--help"], cwd=home,
                                            env=env, capture_output=True, text=True,
                                            encoding="utf-8", timeout=15)
                    self.assertEqual(result.returncode, 0, result.stderr)

    def test_find_executable_honors_pathext_and_skips_account_shims(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shim, real = root / "shim", root / "real"
            shim.mkdir()
            real.mkdir()
            for folder in (shim, real):
                (folder / "tool.cmd").write_text("@exit /b 0", encoding="utf-8")
            env = {"PATH": os.pathsep.join(map(str, (shim, real))), "PATHEXT": ".EXE;.CMD"}
            with patch.object(pc, "WINDOWS", True):
                self.assertEqual(pc.find_executable("tool", env, {shim}), str(real / "tool.cmd"))

    def test_git_bash_runs_generated_launcher_with_unicode_json(self):
        import shlex
        with tempfile.TemporaryDirectory(prefix="mfh 中文 space ") as tmp:
            path = Path(tmp) / "probe"
            args = ['{"text":"中文 & ! %PATH%"}', "a b", ""]
            pc.write_launcher(path, [sys.executable, "-c", "import json,sys; print(json.dumps(sys.argv[1:]))"],
                              pythonpath=ROOT)
            result = subprocess.run(pc.shell_command(shlex.join([path.as_posix(), *args])),
                                    capture_output=True, text=True, encoding="utf-8", timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout), args)

    @unittest.skipUnless(os.name == "nt", "Windows Job Object lifecycle")
    def test_windows_runtime_exit_removes_descendants(self):
        with tempfile.TemporaryDirectory() as tmp:
            ready = Path(tmp) / "ready.json"
            code = (
                "from multi_freehand.runtime import platform_compat as pc\n"
                "import subprocess,sys,time,json,pathlib\n"
                "pc.own_process_tree()\n"
                "child=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)'])\n"
                "pathlib.Path(sys.argv[1]).write_text(json.dumps(child.pid))\n"
                "time.sleep(60)\n"
            )
            parent = subprocess.Popen([sys.executable, "-c", code, str(ready)], cwd=ROOT)
            child_pid = None
            try:
                deadline = time.monotonic() + 10
                while not ready.exists() and time.monotonic() < deadline and parent.poll() is None:
                    time.sleep(0.05)
                self.assertTrue(ready.exists(), "job owner did not start")
                child_pid = json.loads(ready.read_text())
                self.assertTrue(pc.pid_alive(child_pid))
                parent.kill()  # Deliberately bypass graceful shutdown and taskkill /T.
                parent.wait(timeout=10)
                deadline = time.monotonic() + 10
                while pc.pid_alive(child_pid) and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertFalse(pc.pid_alive(child_pid))
            finally:
                if parent.poll() is None:
                    parent.kill()
                parent.wait(timeout=10)
                if child_pid and pc.pid_alive(child_pid):
                    pc.terminate_tree(child_pid, force=True)

    def test_cli_and_all_plugin_help_import(self):
        commands = [[sys.executable, "-m", "multi_freehand", "--help"]]
        commands.extend([sys.executable, str(path), "--help"]
                        for path in sorted(list((ROOT / "plugins").glob("*/*/cli.py")) + list((ROOT / "plugins").glob("*/*/runtime.py"))))
        for command in commands:
            with self.subTest(command=command):
                result = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=20)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_lock_is_exclusive_between_processes_and_released_on_close(self):
        code = (
            "import sys\n"
            "from multi_freehand.runtime import platform_compat as pc\n"
            "with open(sys.argv[1], 'a+') as f:\n"
            " try: pc.flock(f, pc.LOCK_EX | pc.LOCK_NB)\n"
            " except BlockingIOError: sys.exit(7)\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "empty.lock"
            with path.open("a+") as handle:
                pc.flock(handle, pc.LOCK_EX)
                blocked = subprocess.run([sys.executable, "-c", code, str(path)], cwd=ROOT,
                                         capture_output=True, text=True, timeout=10)
                self.assertEqual(blocked.returncode, 7, blocked.stderr)
            acquired = subprocess.run([sys.executable, "-c", code, str(path)], cwd=ROOT,
                                      capture_output=True, text=True, timeout=10)
            self.assertEqual(acquired.returncode, 0, acquired.stderr)

    def test_pid_probe_does_not_terminate_child(self):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                                 **pc.process_options())
        try:
            self.assertTrue(pc.pid_alive(child.pid))
            self.assertIsNone(child.poll())
            pc.terminate_tree(child.pid, force=True)
            child.wait(timeout=10)
            self.assertFalse(pc.pid_alive(child.pid))
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()

    def test_shell_missing_has_actionable_error(self):
        with patch.object(pc.shutil, "which", return_value=None), \
                patch.dict(os.environ, {"MULTI_FREEHAND_BASH": ""}), \
                patch.object(pc, "WINDOWS", True), \
                patch.object(Path, "is_file", return_value=False):
            with self.assertRaisesRegex(RuntimeError, "Git Bash"):
                pc.shell_command("echo hello")

    def test_windows_lock_contention_maps_to_blocking_error(self):
        import errno
        from types import SimpleNamespace
        driver = SimpleNamespace(LK_NBLCK=2, LK_UNLCK=0,
                                 locking=lambda *_: (_ for _ in ()).throw(OSError(errno.EACCES, "busy")))
        with tempfile.TemporaryFile() as handle, patch.object(pc, "WINDOWS", True), \
                patch.dict(sys.modules, {"msvcrt": driver}):
            handle.write(b"abc")
            handle.seek(2)
            with self.assertRaises(BlockingIOError):
                pc.flock(handle, pc.LOCK_EX | pc.LOCK_NB)
            self.assertEqual(handle.tell(), 2)

    def test_generated_cli_shim_handles_spaces_and_unicode(self):
        from multi_freehand.runtime import config as cfg
        with tempfile.TemporaryDirectory(prefix="mfh space-中文-") as tmp:
            home = Path(tmp)
            cfg.ensure_layout(home)
            command = home / "bin" / ("multi-freehand.cmd" if os.name == "nt" else "multi-freehand")
            result = subprocess.run(pc.command_argv([str(command), "--help"]),
                                    capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("usage:", result.stdout.lower())

    @unittest.skipUnless(os.name == "nt", "Native cmd.exe launcher")
    def test_native_cmd_launcher_in_unicode_directory(self):
        from multi_freehand.runtime import config as cfg
        with tempfile.TemporaryDirectory(prefix="mfh cmd 中文 ") as tmp:
            home = Path(tmp)
            cfg.ensure_layout(home)
            result = subprocess.run([str(home / "bin/multi-freehand.cmd"), "--help"],
                                    capture_output=True, text=True, encoding="utf-8", timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("usage:", result.stdout.lower())

    def test_windows_mcp_uses_portable_stdio_client(self):
        from multi_freehand.runtime import mcp
        with patch.object(mcp.os, "name", "nt"), patch.object(mcp, "Stdio"):
            self.assertIsInstance(mcp.open_client("probe", {"command": "unused", "persistent": True}),
                                  mcp.Client)

    def test_windows_launcher_preserves_json_and_metacharacters(self):
        with tempfile.TemporaryDirectory(prefix="mfh launcher-中文-") as tmp:
            path = Path(tmp) / "probe"
            args = ['{"text":"中文 & %PATH% ! ^ \\"quote\\""}', "a b", ""]
            with patch.object(pc, "WINDOWS", True):
                command = pc.write_launcher(
                    path, [sys.executable, "-c", "import json,sys; print(json.dumps(sys.argv[1:]))"],
                    pythonpath=ROOT,
                )
                argv = pc.command_argv([str(command), *args])
            result = subprocess.run(argv, capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout), args)

    def test_npm_windows_launcher_preserves_arguments_without_cmd(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            target = directory / "node_modules/tool/cli.js"
            target.parent.mkdir(parents=True)
            target.write_text("", encoding="utf-8")
            launcher = directory / "tool.cmd"
            launcher.write_text('@node "%dp0%\\node_modules\\tool\\cli.js" %*', encoding="utf-8")
            with patch.object(pc, "WINDOWS", True), \
                    patch.object(pc.shutil, "which", side_effect=lambda name: "node.exe" if name == "node" else name):
                self.assertEqual(pc.command_argv([str(launcher), 'a&b "c" %PATH%']),
                                 ["node.exe", str(target), 'a&b "c" %PATH%'])

    def test_node_bundled_npm_variable_launcher(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            target = directory / "node_modules/npm/bin/npm-cli.js"
            target.parent.mkdir(parents=True)
            target.write_text("", encoding="utf-8")
            (directory / "node.exe").write_bytes(b"fixture")
            launcher = directory / "npm.cmd"
            launcher.write_text('SET "NPM_CLI_JS=%~dp0%\\node_modules\\npm\\bin\\npm-cli.js"\n'
                                '"%NODE_EXE%" "%NPM_CLI_JS%" %*', encoding="utf-8")
            with patch.object(pc, "WINDOWS", True):
                self.assertEqual(pc.command_argv([str(launcher), "--version"]),
                                 [str(directory / "node.exe"), str(target), "--version"])


if __name__ == "__main__":
    unittest.main()
