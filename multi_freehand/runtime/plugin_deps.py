"""插件依赖声明解析与安装。"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable
from . import platform_compat

REPO_ROOT = Path(__file__).resolve().parents[2]
BUNDLED_PLUGINS_ROOT = REPO_ROOT / "plugins"
DEPENDENCY_TYPES = ("python", "npm", "command")
INSTALL_TIMEOUT = 300


def _text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty string")
    return value.strip()


def _module_from_package(package: str) -> str:
    name = re.split(r"[<>=!~;\[\s]", package, maxsplit=1)[0]
    return name.replace("-", "_")


def normalize_dependencies(plugin_id: str, raw: Any) -> list[dict[str, Any]]:
    """Validate and normalize a plugin manifest's dependencies array."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError("dependencies must be an array")
    normalized: list[dict[str, Any]] = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError(f"dependency #{index + 1} must be an object")
        kind = item.get("type")
        if kind not in DEPENDENCY_TYPES:
            raise ValueError(f"dependency #{index + 1} type must be one of {', '.join(DEPENDENCY_TYPES)}")
        if kind == "python":
            package = _text(item.get("package"), "dependencies.package")
            module = item.get("module")
            module = _text(module, "dependencies.module") if module is not None else _module_from_package(package)
            entry: dict[str, Any] = {"type": kind, "package": package, "module": module}
            if item.get("command") is not None:
                entry["command"] = _text(item.get("command"), "dependencies.command")
            normalized.append(entry)
        elif kind == "npm":
            normalized.append({
                "type": kind,
                "package": _text(item.get("package"), "dependencies.package"),
                "command": _text(item.get("command"), "dependencies.command"),
            })
        else:
            entry = {"type": kind, "command": _text(item.get("command"), "dependencies.command")}
            if item.get("hint") is not None:
                entry["hint"] = _text(item.get("hint"), "dependencies.hint")
            normalized.append(entry)
    return normalized


def dependency_label(dependency: dict[str, Any]) -> str:
    if dependency.get("type") == "command":
        return str(dependency["command"])
    return str(dependency["package"])


def _command_available(command: str, which: Callable[[str], str | None]) -> bool:
    if os.sep in command or (os.altsep and os.altsep in command):
        path = Path(command).expanduser()
        return path.is_file() and os.access(path, os.X_OK)
    return bool(which(command))


def _default_find_spec(module: str) -> bool:
    try:
        return importlib.util.find_spec(module) is not None
    except (ImportError, ModuleNotFoundError, ValueError):
        return False


def dependency_available(
    dependency: dict[str, Any],
    *,
    which: Callable[[str], str | None] = shutil.which,
    find_spec: Callable[[str], bool] = _default_find_spec,
) -> bool:
    kind = dependency.get("type")
    command = dependency.get("command")
    if kind == "python":
        return (not command or _command_available(command, which)) and bool(find_spec(str(dependency["module"])))
    if kind == "npm":
        return _command_available(str(command or ""), which)
    return _command_available(str(command or ""), which)


def _run_install(
    argv: list[str],
    *,
    runner: Callable[..., Any],
    timeout: int,
) -> None:
    try:
        proc = runner(platform_compat.command_argv(argv), capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
    except OSError as exc:
        raise RuntimeError(f"cannot run `{argv[0]}`: {exc}") from None
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"`{' '.join(argv)}` timed out after {timeout}s") from None
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        if detail:
            detail = detail.splitlines()[-1][:300]
        raise RuntimeError(f"`{' '.join(argv)}` failed" + (f": {detail}" if detail else ""))


def _install_dependency(
    plugin_id: str,
    dependency: dict[str, Any],
    *,
    runner: Callable[..., Any],
    which: Callable[[str], str | None],
    python: str,
    timeout: int,
) -> None:
    kind = dependency["type"]
    label = dependency_label(dependency)
    if kind == "python":
        argv = [python, "-m", "pip", "install", str(dependency["package"])]
    elif kind == "npm":
        npm = which("npm")
        if not npm:
            raise RuntimeError(f"cannot install npm package `{label}`: npm is not available in PATH")
        argv = [npm, "install", "-g", str(dependency["package"])]
    else:
        hint = f" ({dependency['hint']})" if dependency.get("hint") else ""
        raise RuntimeError(f"required command `{label}` is missing; install it and retry{hint}")
    _run_install(argv, runner=runner, timeout=timeout)


def ensure_plugin_dependencies(
    plugin: dict[str, Any],
    *,
    runner: Callable[..., Any] | None = None,
    which: Callable[[str], str | None] | None = None,
    find_spec: Callable[[str], bool] | None = None,
    python: str | None = None,
    timeout: int = INSTALL_TIMEOUT,
) -> list[dict[str, Any]]:
    """Install missing dependencies declared by a plugin; return the installed entries."""
    runner = runner or subprocess.run
    which = which or shutil.which
    find_spec = find_spec or _default_find_spec
    python = python or sys.executable
    plugin_id = str(plugin.get("id") or "plugin")
    installed: list[dict[str, Any]] = []
    for dependency in plugin.get("dependencies") or []:
        if dependency_available(dependency, which=which, find_spec=find_spec):
            continue
        _install_dependency(
            plugin_id,
            dependency,
            runner=runner,
            which=which,
            python=python,
            timeout=timeout,
        )
        importlib.invalidate_caches()
        if not dependency_available(dependency, which=which, find_spec=find_spec):
            raise RuntimeError(f"dependency `{dependency_label(dependency)}` is still unavailable after installation")
        installed.append(dependency)
    return installed


def prepare(home: Path, plugin: dict) -> None:
    """先解析插件实际使用的解释器，再在对应环境检查和补装。"""
    deps = plugin["dependencies"]
    if not deps:
        return
    from . import plugin_settings

    shim_dir = (home / "bin").resolve()
    search = os.pathsep.join(p for p in os.get_exec_path() if Path(p).resolve() != shim_dir)
    targets = {}
    hook = plugin.get("dependencyEnvironments")
    if hook:
        argv = [sys.executable if hook[0] in ("python", "python3") else hook[0], *hook[1:]]
        try:
            proc = subprocess.run(platform_compat.command_argv(argv), cwd=plugin["path"], input=json.dumps(plugin_settings.read(home, plugin)),
                                  env={**os.environ, "PATH": search, "MULTI_FREEHAND_HOME": str(home),
                                       "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"},
                                  text=True, encoding="utf-8", capture_output=True, timeout=15)
        except subprocess.TimeoutExpired:
            raise RuntimeError("dependency environment lookup timed out") from None
        if proc.returncode:
            raise RuntimeError("cannot resolve dependency environment: " + proc.stderr.strip()[-300:])
        targets = json.loads(proc.stdout)
        if not isinstance(targets, dict):
            raise ValueError("invalid dependency environments")
    for dep in deps:
        environments = targets.get(dep.get("module"), [{}])
        if not isinstance(environments, list) or not environments:
            raise ValueError(f"missing environment for {dependency_label(dep)}")
        for target in environments:
            if not isinstance(target, dict):
                raise ValueError("invalid dependency environment")
            python = target.get("python", sys.executable)
            effective = {**dep, **({"command": target["command"]} if "command" in target else {})}
            if not isinstance(python, str) or not python or ("command" in effective and
                    (not isinstance(effective["command"], str) or not effective["command"])):
                raise ValueError(f"invalid environment for {dependency_label(dep)}")

            def can_import(module):
                return subprocess.run([python, "-c", "import importlib,sys; importlib.import_module(sys.argv[1])",
                                       module], capture_output=True, timeout=30).returncode == 0

            try:
                ensure_plugin_dependencies({**plugin, "dependencies": [effective]}, python=python,
                                           which=lambda cmd: shutil.which(cmd, path=search), find_spec=can_import)
            except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
                raise RuntimeError(f"{dependency_label(dep)} ({python}): {exc}") from None


def bundled_python_dependencies(root: Path | None = None) -> list[str]:
    """Collect pip requirement strings from bundled plugin manifests."""
    plugins_root = Path(root) if root is not None else BUNDLED_PLUGINS_ROOT
    requirements: list[str] = []
    if not plugins_root.is_dir():
        return requirements
    for manifest in sorted(plugins_root.rglob("plugin.json")):
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        raw = data.get("dependencies") if isinstance(data, dict) else None
        if not isinstance(raw, list):
            continue
        for item in raw:
            if not isinstance(item, dict) or item.get("type") != "python":
                continue
            package = item.get("package")
            if isinstance(package, str) and package.strip() and package.strip() not in requirements:
                requirements.append(package.strip())
    return requirements
