"""Tests for plugin dependency declarations and installation."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from multi_freehand.runtime import pet_window, plugin_deps, plugin_registry

REPO = Path(__file__).resolve().parents[1]


class PluginDependencyTests(unittest.TestCase):
    def test_runtime_isolates_missing_dependency_and_allows_retry(self):
        from multi_freehand.runtime.router import Router

        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            for name in ("ok", "broken"):
                path = home / "plugins" / name
                path.mkdir(parents=True)
                manifest = {"kind": "internal", "cli": ["true"]}
                if name == "broken":
                    manifest["dependencies"] = [{"type": "command", "command": "missing-test-binary-318"}]
                (path / "plugin.json").write_text(json.dumps(manifest))
            router = Router(home)
            try:
                router.start()
                inventory = {p["id"]: p for p in plugin_registry.plugin_inventory(home)}
                self.assertFalse(inventory["broken"]["enabled"])
                self.assertIn("missing-test-binary-318", inventory["broken"]["dependencyError"])
                self.assertTrue(inventory["ok"]["enabled"])
                with patch.object(plugin_deps, "ensure_plugin_dependencies", return_value=[]):
                    plugin_registry.set_plugin_enabled(home, "broken", True)
                self.assertTrue(plugin_registry.require_plugin(home, "broken")["enabled"])
            finally:
                router.close()

    def test_normalize_dependencies_validates_and_defaults_module(self):
        normalized = plugin_deps.normalize_dependencies("demo", [
            {"type": "python", "package": "demo-pkg>=1.0", "command": "demo"},
            {"type": "npm", "package": "@scope/demo@1.0.0", "command": "demo-cli"},
            {"type": "command", "command": "curl", "hint": "install curl"},
        ])
        self.assertEqual(normalized, [
            {"type": "python", "package": "demo-pkg>=1.0", "module": "demo_pkg", "command": "demo"},
            {"type": "npm", "package": "@scope/demo@1.0.0", "command": "demo-cli"},
            {"type": "command", "command": "curl", "hint": "install curl"},
        ])
        for raw in (
            "nope",
            [{"type": "unknown"}],
            [{"type": "python"}],
            [{"type": "npm", "package": "@scope/demo"}],
            [{"type": "command"}],
        ):
            with self.assertRaises(ValueError):
                plugin_deps.normalize_dependencies("demo", raw)

    def test_bili_command_cannot_mask_missing_module_in_account_python(self):
        plugin = next(p for p in plugin_registry.discover(REPO / "plugins") if p["id"] == "bili")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cli_python = root / "cli-python"
            cli_python.write_text('#!/bin/sh\nexit 0\n')
            cli_python.chmod(0o755)
            cli = root / "bili"
            cli.write_text(f"#!{cli_python}\n")
            cli.chmod(0o755)
            account_python = root / "account-python"
            account_python.write_text('#!/bin/sh\n[ "$1" = "-m" ] && exit 1\nexit 2\n')
            account_python.chmod(0o755)
            config = {"accounts": {"alice": {"cli": [str(cli)], "python": str(account_python)}}}
            with patch("multi_freehand.runtime.plugin_settings.read", return_value=config):
                with self.assertRaisesRegex(RuntimeError, rf"{account_python} -m pip install bilibili-api-python"):
                    plugin_deps.prepare(root, plugin)

    def test_default_plugin_installs_local_wheel_before_startup_hook(self):
        import os
        import subprocess
        import sys
        import zipfile

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            subprocess.run([sys.executable, "-m", "venv", str(root / "venv")], check=True)
            python = root / "venv/bin/python"
            wheel = root / "offline_probe-1.0-py3-none-any.whl"
            with zipfile.ZipFile(wheel, "w") as z:
                z.writestr("offline_probe.py", "value = 11\n")
                info = "offline_probe-1.0.dist-info/"
                z.writestr(info + "WHEEL", "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
                z.writestr(info + "METADATA", "Metadata-Version: 2.1\nName: offline-probe\nVersion: 1.0\n")
                z.writestr(info + "RECORD", "")
            path = root / "home/plugins/probe"
            path.mkdir(parents=True)
            (path / "plugin.json").write_text(json.dumps({
                "kind": "internal", "cli": ["true"],
                "dependencies": [{"type": "python", "module": "offline_probe", "package": str(wheel)}],
                "pluginInit": ["python3", "-c", "from offline_probe import value; open('ready','w').write(str(value))"],
            }))
            subprocess.run([str(python), "-c", "from multi_freehand.runtime.router import Router; "
                            "import sys; r=Router(sys.argv[1]); r.start(); r.close()", str(root / "home")],
                           cwd=REPO, check=True, env={**os.environ, "PIP_NO_INDEX": "1", "PIP_DISABLE_PIP_VERSION_CHECK": "1"})
            self.assertEqual((path / "ready").read_text(), "11")

    def test_desktop_pet_installs_only_for_local_request(self):
        handler = SimpleNamespace(server=SimpleNamespace(server_port=8812), client_address=("127.0.0.1", 123),
                                  headers={"Host": "127.0.0.1:8812", "Origin": "https://remote.invalid"})
        with tempfile.TemporaryDirectory() as tmp, patch.object(pet_window, "executable",
                side_effect=[None, None, "/test/electron"]) as lookup, patch("shutil.which", return_value="/test/npm"), \
                patch("subprocess.run", return_value=SimpleNamespace(returncode=0)) as install, \
                patch("subprocess.Popen") as launch:
            with self.assertRaisesRegex(ValueError, "local workbench"):
                pet_window.launch(Path(tmp), handler, "default", None, True)
            lookup.assert_not_called()
            handler.headers["Origin"] = "http://127.0.0.1:8812"
            pet_window.launch(Path(tmp), handler, "default", None, True)
            desktop = Path(tmp) / "runtime/pet-desktop"
            self.assertEqual(install.call_args.args[0][1:],
                             ["install", "--prefix", str(desktop), "--cache", str(desktop / "npm-cache"), "electron@39.8.10"])
            self.assertEqual(launch.call_args.args[0][0], "/test/electron")

    def test_bundled_python_dependencies_reads_manifests(self):
        requirements = plugin_deps.bundled_python_dependencies(REPO / "plugins")
        self.assertIn("bilibili-cli==0.6.2", requirements)
        self.assertIn("bilibili-api-python==17.4.2", requirements)
        self.assertIn("qrcode", requirements)

    def test_ensure_plugin_dependencies_installs_missing_python_and_npm(self):
        state = {"python": False, "npm": False}
        calls = []

        def runner(argv, **kwargs):
            calls.append(argv)
            if argv[1:4] == ["-m", "pip", "install"]:
                state["python"] = True
            elif argv[1:3] == ["install", "-g"]:
                state["npm"] = True
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        def which(name):
            if name == "npm":
                return "/usr/bin/npm"
            if name == "demo-cli":
                return "/usr/local/bin/demo-cli" if state["npm"] else None
            return None

        def find_spec(module):
            return module == "demo_pkg" and state["python"]

        plugin = {
            "id": "demo",
            "dependencies": [
                {"type": "python", "package": "demo-pkg>=1.0", "module": "demo_pkg"},
                {"type": "npm", "package": "@scope/demo@1.0.0", "command": "demo-cli"},
            ],
        }
        installed = plugin_deps.ensure_plugin_dependencies(
            plugin, runner=runner, which=which, find_spec=find_spec, python="/venv/python",
        )
        self.assertEqual(len(installed), 2)
        self.assertEqual(calls, [
            ["/venv/python", "-m", "pip", "install", "demo-pkg>=1.0"],
            ["/usr/bin/npm", "install", "-g", "@scope/demo@1.0.0"],
        ])
        self.assertEqual(
            plugin_deps.ensure_plugin_dependencies(plugin, runner=runner, which=which, find_spec=find_spec),
            [],
        )

    def test_ensure_plugin_dependencies_reports_missing_command_and_install_failure(self):
        plugin = {"id": "demo", "dependencies": [{"type": "command", "command": "missing-tool"}]}
        with self.assertRaisesRegex(RuntimeError, "missing-tool"):
            plugin_deps.ensure_plugin_dependencies(plugin, which=lambda name: None)

        calls = []

        def failing_runner(argv, **kwargs):
            calls.append(argv)
            return SimpleNamespace(returncode=1, stdout="", stderr="ERROR: No matching distribution\n")

        broken = {
            "id": "demo",
            "dependencies": [{"type": "python", "package": "missing-pkg", "module": "missing_mod"}],
        }
        with self.assertRaisesRegex(RuntimeError, "No matching distribution"):
            plugin_deps.ensure_plugin_dependencies(
                broken, runner=failing_runner, which=lambda name: None, find_spec=lambda module: False,
            )
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1:], ["-m", "pip", "install", "missing-pkg"])

    def test_set_plugin_enabled_installs_dependencies_before_enabling(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            plugin_dir = home / "plugins" / "external" / "demo"
            plugin_dir.mkdir(parents=True)
            manifest = {
                "kind": "external",
                "enabled": False,
                "cli": ["python3", "cli.py"],
                "dependencies": [{"type": "python", "package": "demo-pkg", "module": "demo_pkg"}],
            }
            (plugin_dir / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
            with patch.object(plugin_deps, "ensure_plugin_dependencies", return_value=[]) as ensure:
                result = plugin_registry.set_plugin_enabled(home, "demo", True)
            self.assertEqual(result, {"id": "demo", "enabled": True})
            ensure.assert_called_once()
            updated = json.loads((plugin_dir / "plugin.json").read_text(encoding="utf-8"))
            self.assertTrue(updated["enabled"])

            plugin_registry.set_plugin_enabled(home, "demo", False)
            with patch.object(plugin_deps, "ensure_plugin_dependencies", side_effect=RuntimeError("boom")):
                with self.assertRaisesRegex(plugin_registry.PluginError, "plugin demo: .*demo-pkg.*boom"):
                    plugin_registry.set_plugin_enabled(home, "demo", True)
            still_disabled = json.loads((plugin_dir / "plugin.json").read_text(encoding="utf-8"))
            self.assertFalse(still_disabled["enabled"])


if __name__ == "__main__":
    unittest.main()
