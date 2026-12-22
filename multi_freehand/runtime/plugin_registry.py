"""插件清单的发现、校验、查询及管理，不执行插件代码。"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from . import config as cfg, plugin_deps, plugin_settings

REPO_ROOT = Path(__file__).resolve().parents[2]
BUNDLED_PLUGINS_ROOT = REPO_ROOT / "plugins"


class PluginError(RuntimeError):
    pass


def _manifest(root: Path, directory: Path) -> dict[str, Any]:
    manifest_path = directory / "plugin.json"
    data = cfg.read_json(manifest_path, None)
    if not isinstance(data, dict):
        raise PluginError(f"invalid plugin manifest: {manifest_path}")
    plugin_id = directory.name
    try:
        cfg.validate_agent_id(plugin_id)
    except ValueError as exc:
        raise PluginError(f"invalid plugin id {plugin_id!r}: {exc}") from None
    kind = data.get("kind")
    if not isinstance(kind, str) or not kind.strip():
        raise PluginError(f"plugin {plugin_id} must define a kind")
    if kind == "backend" and not isinstance(data.get("backend"), str):
        raise PluginError(f"backend plugin {plugin_id} must declare a transport module")
    commands = {}
    for key in (
        "runtime",
        "cli",
        "modelAdapter",
        "modelCatalog",
        "system",
        "events",
        "chatTurnPrefix",
        "taskTurnPrefix",
        "account",
        "agentInit",
        "agentStateInit",
        "pluginInit",
        "dependencyEnvironments",
    ):
        command = data.get(key)
        if kind.strip() == "internal" and key in ("runtime", "cli", "events", "chatTurnPrefix", "taskTurnPrefix"):
            # Internal plugins are file-based only; ignore legacy command registrations,
            # including already installed copies.
            command = None
        if command is not None:
            if not isinstance(command, list) or not command or not all(isinstance(arg, str) and arg for arg in command):
                raise PluginError(f"plugin {plugin_id} {key} must be a non-empty command array")
        commands[key] = command
    if kind.strip() != "internal" and not (commands.get("runtime") or commands.get("cli")):
        raise PluginError(f"plugin {plugin_id} must define a runtime or cli command array")
    storage = data.get("storage")
    if storage is not None and not isinstance(storage, str):
        raise PluginError(f"plugin {plugin_id} storage must name a Python module file")
    bins: dict[str, list[str]] = {}
    raw_bins = data.get("bin")
    if raw_bins is not None:
        if not isinstance(raw_bins, dict):
            raise PluginError(f"plugin {plugin_id} bin must be a map of command name to command array")
        for name, command in raw_bins.items():
            if (
                not isinstance(name, str)
                or not name
                or name == "multi-freehand"
                or "/" in name
                or "\\" in name
                or name in (".", "..")
            ):
                raise PluginError(f"plugin {plugin_id} has an invalid bin name: {name!r}")
            if not isinstance(command, list) or not command or not all(isinstance(arg, str) and arg for arg in command):
                raise PluginError(f"plugin {plugin_id} bin {name} must be a non-empty command array")
            bins[name] = list(command)
    channel = data.get("channel")
    resolved_channel: dict[str, Any] | None = None
    if channel is not None:
        if not isinstance(channel, dict):
            raise PluginError(f"plugin {plugin_id} channel must be an object")
        resolved_channel = {"label": str(channel.get("label") or plugin_id)}
        create = channel.get("create")
        if create is not None:
            if (
                not isinstance(create, dict)
                or not isinstance(create.get("label"), str)
                or not create["label"].strip()
                or not isinstance(create.get("url"), str)
                or not create["url"].strip()
            ):
                raise PluginError(f"plugin {plugin_id} channel.create must define label and url")
            resolved_channel["create"] = {"label": create["label"], "url": create["url"]}
        login = channel.get("login")
        if login is not None:
            if login != "qr":
                raise PluginError(f"plugin {plugin_id} channel.login only supports qr")
            resolved_channel["login"] = "qr"
        fields = channel.get("fields")
        if fields is not None:
            if not isinstance(fields, list):
                raise PluginError(f"plugin {plugin_id} channel.fields must be an array")
            normalized_fields: list[dict[str, Any]] = []
            for field in fields:
                if (
                    not isinstance(field, dict)
                    or not isinstance(field.get("key"), str)
                    or not field["key"]
                    or not isinstance(field.get("label"), str)
                    or not field["label"]
                ):
                    raise PluginError(f"plugin {plugin_id} channel field must define key and label")
                item = {"key": field["key"], "label": field["label"]}
                if isinstance(field.get("placeholder"), str):
                    item["placeholder"] = field["placeholder"]
                if field.get("secret") is True:
                    item["secret"] = True
                if field.get("optional") is True:
                    item["optional"] = True
                normalized_fields.append(item)
            resolved_channel["fields"] = normalized_fields
        keys = channel.get("credentialKeys")
        if keys is not None:
            if not isinstance(keys, list) or not all(isinstance(key, str) and key for key in keys):
                raise PluginError(f"plugin {plugin_id} channel.credentialKeys must be a string array")
            resolved_channel["credentialKeys"] = list(keys)
        hint_key = channel.get("hintKey")
        if hint_key is not None:
            if not isinstance(hint_key, str) or not hint_key:
                raise PluginError(f"plugin {plugin_id} channel.hintKey must be a string")
            resolved_channel["hintKey"] = hint_key
    bound_accounts = data.get("boundAccounts", False)
    if type(bound_accounts) is not bool:
        raise PluginError(f"plugin {plugin_id} boundAccounts must be a boolean")
    try:
        dependencies = plugin_deps.normalize_dependencies(plugin_id, data.get("dependencies"))
    except ValueError as exc:
        raise PluginError(f"plugin {plugin_id} dependencies: {exc}") from None
    return {
        "id": plugin_id,
        "boundAccounts": bound_accounts,
        "kind": kind.strip(),
        "description": str(data.get("description") or "").strip(),
        "enabled": data.get("enabled") is not False,
        "dependencyError": data.get("dependencyError"),
        **commands,
        "storage": storage,
        "backend": data.get("backend"),
        "bin": bins,
        "channel": resolved_channel,
        "dependencies": dependencies,
        "path": directory,
        "root": root.resolve(),
        "relative": directory.relative_to(root).as_posix(),
    }


def discover(root: Path) -> list[dict[str, Any]]:
    if not root.exists():
        return []
    found: list[dict[str, Any]] = []

    def visit(directory: Path) -> None:
        # Retire installed copies as well as the removed bundled Growth plugin.
        # Leave their historical state on disk, but never load or invoke them.
        if directory.relative_to(root).as_posix() == "internal/growth":
            return
        if (directory / "plugin.json").is_file():
            if directory.name != "local":
                found.append(_manifest(root, directory))
            return
        for child in sorted(directory.iterdir()):
            if child.name.startswith(".") or child.name.startswith("_"):
                continue
            if child.is_dir():
                visit(child)

    visit(root)
    seen: set[str] = set()
    for plugin in found:
        if plugin["id"] in seen:
            raise PluginError(f"duplicate plugin id: {plugin['id']}")
        seen.add(plugin["id"])
    return sorted(found, key=lambda item: item["id"])


def _plugin_roots(home: Path) -> list[Path]:
    roots: list[Path] = []
    if BUNDLED_PLUGINS_ROOT.is_dir():
        roots.append(BUNDLED_PLUGINS_ROOT)
    extra = Path(home) / "plugins"
    if extra.is_dir():
        roots.append(extra)
    return roots


def _overrides_path(home: Path) -> Path:
    return Path(home) / "runtime" / "plugins.json"


def _read_overrides(home: Path) -> dict[str, dict[str, Any]]:
    value = cfg.read_json(_overrides_path(home), {})
    if not isinstance(value, dict):
        return {}
    return {
        key: dict(item)
        for key, item in value.items()
        if isinstance(key, str) and isinstance(item, dict)
    }


def _write_overrides(home: Path, value: dict[str, dict[str, Any]]) -> None:
    cfg.write_json(_overrides_path(home), value)


def list_plugins(home: Path) -> list[dict[str, Any]]:
    found: dict[str, dict[str, Any]] = {}
    for root in _plugin_roots(home):
        for plugin in discover(root):
            found.setdefault(plugin["id"], plugin)
    overrides = _read_overrides(home)
    for plugin_id, plugin in found.items():
        override = overrides.get(plugin_id)
        if not override:
            continue
        if "enabled" in override:
            plugin["enabled"] = bool(override["enabled"])
        if "dependencyError" in override:
            plugin["dependencyError"] = override["dependencyError"]
    return sorted(found.values(), key=lambda item: item["id"])


def plugin_inventory(home: Path, *, kind: str | None = None) -> list[dict[str, Any]]:
    inventory: list[dict[str, Any]] = []
    for plugin in list_plugins(home):
        if kind and plugin["kind"] != kind:
            continue
        item: dict[str, Any] = {
            "id": plugin["id"],
            "kind": plugin["kind"],
            "relative": plugin["relative"],
            "description": plugin["description"],
            "enabled": bool(plugin.get("enabled", True)),
            "config": plugin_settings.read(home, plugin),
        }
        schema = plugin_settings.schema(plugin)
        if plugin["dependencyError"]:
            item["dependencyError"] = plugin["dependencyError"]
        if schema is not None:
            item["configSchema"] = schema
        inventory.append(item)
    return inventory


def prepare_dependencies(home: Path, plugin: dict) -> None:
    try:
        plugin_deps.prepare(home, plugin)
    except (RuntimeError, OSError, ValueError) as exc:
        overrides = _read_overrides(home)
        overrides[plugin["id"]] = {"enabled": False, "dependencyError": str(exc)}
        _write_overrides(home, overrides)
        raise PluginError(f"plugin {plugin['id']}: {exc}") from None


def set_plugin_enabled(home: Path, name: str, enabled: bool) -> dict[str, Any]:
    cfg.validate_agent_id(name)
    plugin = get_plugin(home, name)
    if plugin is None:
        raise ValueError(f"Unknown plugin: {name}")
    was_enabled = bool(plugin.get("enabled", True))
    if enabled:
        if plugin["kind"] == "backend" and any(
            p["kind"] == "backend" and p["enabled"] and p["id"] != name for p in list_plugins(home)
        ):
            raise PluginError("Disable the other backend before enabling this one")
        prepare_dependencies(home, plugin)
    overrides = _read_overrides(home)
    overrides[name] = {"enabled": enabled}
    _write_overrides(home, overrides)
    if enabled and not was_enabled:
        from . import plugins
        updated = get_plugin(home, name)
        if updated is not None:
            updated["enabled"] = True
            plugins.init_plugin(home, updated)
            for record in cfg.list_agent_records(home):
                plugins.init_agent(home, record, only=updated)
    return {"id": name, "enabled": enabled}


def set_plugin_config(home: Path, name: str, config: dict[str, Any]) -> dict[str, Any]:
    cfg.validate_agent_id(name)
    plugin = get_plugin(home, name)
    if plugin is None:
        raise ValueError(f"Unknown plugin: {name}")
    plugin_settings.write(home, name, config)
    if plugin.get("channel") is not None and isinstance(config.get("accounts"), dict):
        from . import channels

        for account, settings in config["accounts"].items():
            if isinstance(account, str) and isinstance(settings, dict):
                title = settings.get("title")
                if isinstance(title, str) and title.strip():
                    channels.sync_chat_titles(home, name, account, title)
    return {"id": name, "config": config}


def get_plugin(home: Path, name: str) -> dict[str, Any] | None:
    for plugin in list_plugins(home):
        if plugin["id"] == name:
            return plugin
    return None


def channel_plugin(home: Path, name: str) -> dict[str, Any] | None:
    plugin = get_plugin(home, name)
    return (
        plugin
        if plugin is not None and plugin["kind"] == "external" and plugin.get("enabled", True)
        else None
    )


def require_plugin(home: Path, name: str) -> dict[str, Any]:
    plugin = get_plugin(home, name)
    if plugin is None:
        raise PluginError(f"unknown plugin: {name}")
    if not plugin.get("enabled", True):
        raise PluginError(f"plugin is disabled: {name}")
    return plugin


def require_channel_plugin(home: Path, name: str) -> dict[str, Any]:
    plugin = channel_plugin(home, name)
    if plugin is None:
        raise PluginError(
            f"no channel plugin is registered for {name!r}; add a plugin under {Path(home) / 'plugins'} "
            "or the repository plugins/ directory"
        )
    return plugin
