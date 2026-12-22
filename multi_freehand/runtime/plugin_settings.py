"""插件配置的持久化规则：未保存时使用 schema 默认值；已保存的空对象也是配置。"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any



def _object(path: Path) -> dict[str, Any] | None:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    try:
        value = json.loads(text)
    except ValueError as exc:
        raise ValueError(f"Invalid JSON in {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise ValueError(f"{path} must contain a JSON object")
    return value


def schema(plugin: dict) -> dict | None:
    return _object(Path(plugin["path"]) / "config.schema.json")


def defaults(schema: dict | None) -> dict:
    value = (schema or {}).get("default", {})
    if not isinstance(value, dict):
        raise ValueError("Plugin config default must be an object")
    return value


def exchange(home: Path, plugin: dict, op: str, **data):
    from . import config as cfg, plugin_registry
    module = plugin.get("storage")
    if not module:
        raise plugin_registry.PluginError(f"plugin {plugin['id']} has no storage interface")
    path = (plugin["path"] / module).resolve()
    root = Path(plugin.get("root") or plugin["path"]).resolve()
    if not path.is_file():
        bundled = Path(plugin_registry.BUNDLED_PLUGINS_ROOT).resolve()
        fallback = (bundled / str(plugin.get("relative") or "") / module).resolve()
        if fallback.is_file():
            path, root = fallback, bundled
    path.relative_to(root)
    return _provider(path, path.stat().st_mtime_ns)(cfg.plugin_state_dir(home, plugin["id"]), op, data)


@lru_cache(maxsize=32)
def _provider(path, modified):
    namespace = {"__name__": "plugin_storage", "__file__": str(path)}
    exec(compile(path.read_bytes(), str(path), "exec"), namespace)
    return namespace["exchange"]


def read(home: Path, plugin: dict) -> dict:
    value = exchange(home, plugin, "config.read") if plugin.get("storage") else None
    return value if value is not None else defaults(schema(plugin))


def write(home: Path, name: str, config: dict) -> None:
    from . import plugin_registry
    exchange(home, plugin_registry.get_plugin(home, name), "config.write", value=config)
