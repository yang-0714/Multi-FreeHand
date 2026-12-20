"""Channel accounts: credential storage, inventory, verification, and QR login sessions."""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any

from . import config as cfg, plugin_settings, plugin_registry, plugins

ACCOUNT_RE = re.compile(r"^[a-zA-Z0-9_-]+$")
LOGIN_TTL_S = 180.0


def _identifier(value: Any) -> str:
    if not isinstance(value, str) or not cfg.ID_RE.fullmatch(value):
        raise ValueError(f"Invalid identifier: {value!r}")
    return value


def _account(value: Any) -> str:
    if not isinstance(value, str) or not ACCOUNT_RE.fullmatch(value):
        raise ValueError(f"Invalid channel account: {value!r}")
    return value


def read_channel_credential(home: Path, plugin: str, account: str) -> dict:
    return plugin_settings.exchange(home, _channel_plugin(home, plugin), "credential.read", account=_account(account)) or {}


def write_channel_credential(home: Path, plugin: str, account: str, value: dict) -> None:
    plugin_settings.exchange(home, _channel_plugin(home, plugin), "credential.write", account=_account(account), value=value)


def _channel_manifest(plugin: dict[str, Any]) -> dict[str, Any] | None:
    channel = plugin.get("channel")
    return channel if isinstance(channel, dict) else None


def _channel_plugin(home: Path, plugin_id: str) -> dict[str, Any]:
    _identifier(plugin_id)
    if plugin_id == "local":
        raise ValueError("Local is built into the runtime, not a channel plugin")
    plugin = plugin_registry.get_plugin(home, plugin_id)
    if plugin is None:
        raise ValueError(f"Unknown plugin: {plugin_id}")
    if _channel_manifest(plugin) is None:
        raise ValueError(f"Plugin {plugin_id} is not a channel plugin")
    return plugin


def _single_line(value: Any) -> str:
    text = value.strip() if isinstance(value, str) else ""
    if not text or "\n" in text or "\r" in text:
        return ""
    return text


def _next_account_id(accounts: dict[str, Any]) -> str:
    index = 1
    while f"account{index}" in accounts:
        index += 1
    return f"account{index}"


def sync_chat_titles(home: Path, plugin_id: str, account: str, title: str) -> None:
    title = _single_line(title)
    if not title:
        return
    for record in cfg.list_agent_records(Path(home)):
        if (
            record.get("kind") == "chat"
            and record.get("channel") == plugin_id
            and record.get("account") == account
            and record.get("title") != title
        ):
            cfg.write_agent_record(Path(home), {**record, "title": title})


def _account_label(plugin: dict[str, Any]) -> str:
    schema = plugin_settings.schema(plugin)
    label = _single_line(schema.get("title")) if isinstance(schema, dict) else ""
    if label:
        return label
    channel = _channel_manifest(plugin) or {}
    return _single_line(channel.get("label"))


def _title_from_verify(label: str, result: dict[str, Any]) -> str:
    for key in ("botName", "uname", "login", "username", "nickname", "name"):
        name = _single_line(result.get(key))
        if name:
            return f"{label}:{name}" if label else name
    return ""


def _set_account_title(
    home: Path,
    plugin: dict[str, Any],
    plugin_id: str,
    account: str,
    title: str,
) -> None:
    title = _single_line(title)
    if not title:
        return
    config = plugin_settings.read(home, plugin)
    accounts = config.get("accounts")
    if not isinstance(accounts, dict) or account not in accounts:
        return
    settings = accounts.get(account)
    current = dict(settings) if isinstance(settings, dict) else {}
    if current.get("title") != title:
        current["title"] = title
        accounts[account] = current
        plugin_settings.write(home, plugin_id, config)
    sync_chat_titles(home, plugin_id, account, title)


def required_channel_keys(channel: dict[str, Any]) -> list[str]:
    fields = channel.get("fields")
    if isinstance(fields, list) and fields:
        return [
            str(field["key"])
            for field in fields
            if isinstance(field, dict) and isinstance(field.get("key"), str) and not field.get("optional")
        ]
    keys = channel.get("credentialKeys")
    return [str(key) for key in keys if isinstance(key, str)] if isinstance(keys, list) else []


def credential_configured(channel: dict, credential: dict) -> bool:
    keys = required_channel_keys(channel)
    return bool(keys) and all(isinstance(credential.get(key), str) and credential[key] for key in keys)


def _account_view(
    home: Path,
    plugin_id: str,
    account: str,
    settings: dict[str, Any],
    channel: dict[str, Any],
    records: list[dict[str, Any]],
) -> dict[str, Any]:
    credential = read_channel_credential(home, plugin_id, account)
    fields = channel.get("fields") if isinstance(channel.get("fields"), list) else []
    values: dict[str, str] = {}
    configured_fields: list[str] = []
    for field in fields:
        if not isinstance(field, dict) or not isinstance(field.get("key"), str):
            continue
        key = field["key"]
        value = credential.get(key)
        if isinstance(value, str) and value:
            configured_fields.append(key)
            if not field.get("secret"):
                values[key] = value
    configured = credential_configured(channel, credential)
    view: dict[str, Any] = {
        "account": account,
        "configured": configured,
        "configuredFields": configured_fields,
    }
    title = settings.get("title")
    if isinstance(title, str) and title:
        view["title"] = title
    if values:
        view["values"] = values
    hint_key = channel.get("hintKey")
    hint = credential.get(hint_key) if isinstance(hint_key, str) and hint_key else None
    if isinstance(hint, str) and hint:
        view["hint"] = hint
    bound = next(
        (
            record["id"]
            for record in records
            if record.get("kind") == "chat"
            and record.get("channel") == plugin_id
            and record.get("account") == account
            and isinstance(record.get("id"), str)
        ),
        None,
    )
    if bound:
        view["boundChat"] = bound
    return view


def channel_inventory(home: Path) -> list[dict[str, Any]]:
    home = Path(home)
    records = cfg.list_agent_records(home)
    result: list[dict[str, Any]] = []
    for plugin in plugin_registry.list_plugins(home):
        channel = _channel_manifest(plugin)
        if channel is None:
            continue
        config = plugin_settings.read(home, plugin)
        accounts_config = config.get("accounts") if isinstance(config.get("accounts"), dict) else {}
        item: dict[str, Any] = {
            "id": plugin["id"],
            "label": str(channel.get("label") or plugin["id"]),
            "enabled": bool(plugin.get("enabled", True)),
            "fields": channel.get("fields") if isinstance(channel.get("fields"), list) else [],
            "accounts": [],
        }
        create = channel.get("create")
        if isinstance(create, dict) and isinstance(create.get("label"), str) and isinstance(create.get("url"), str):
            item["create"] = {"label": create["label"], "url": create["url"]}
        if channel.get("login") == "qr":
            item["login"] = "qr"
        for account, settings in accounts_config.items():
            if not isinstance(account, str) or not ACCOUNT_RE.fullmatch(account):
                continue
            item["accounts"].append(
                _account_view(
                    home,
                    plugin["id"],
                    account,
                    settings if isinstance(settings, dict) else {},
                    channel,
                    records,
                )
            )
        result.append(item)
    return result


def add_channel_account(
    home: Path,
    plugin_id: str,
    account: str | None = None,
    title: str | None = None,
) -> dict[str, Any]:
    home = Path(home)
    plugin = _channel_plugin(home, plugin_id)
    if account is not None:
        account = _account(account)
    if title is not None and not isinstance(title, str):
        raise ValueError("Channel account title must be a string")
    trimmed = title.strip() if isinstance(title, str) else ""
    if trimmed and ("\n" in trimmed or "\r" in trimmed):
        raise ValueError("Channel account title must be a single line")
    config = plugin_settings.read(home, plugin)
    accounts = config.get("accounts")
    if accounts is None:
        accounts = {}
        config["accounts"] = accounts
    if not isinstance(accounts, dict):
        raise ValueError("Channel config accounts must be an object")
    if account is None:
        account = _next_account_id(accounts)
    if account in accounts:
        raise ValueError(f"Channel account already exists: {plugin_id}:{account}")
    accounts[account] = {"title": trimmed} if trimmed else {}
    plugin_settings.write(home, plugin_id, config)
    return {"plugin": plugin_id, "account": account}


def delete_channel_account(home: Path, plugin_id: str, account: str) -> dict[str, Any]:
    home = Path(home)
    plugin = _channel_plugin(home, plugin_id)
    account = _account(account)
    config = plugin_settings.read(home, plugin)
    accounts = config.get("accounts")
    if not isinstance(accounts, dict) or account not in accounts:
        raise ValueError(f"Unknown channel account: {plugin_id}:{account}")
    accounts.pop(account)
    plugin_settings.write(home, plugin_id, config)
    plugin_settings.exchange(home, plugin, "credential.delete", account=account)
    return {"plugin": plugin_id, "account": account, "removed": True}


def set_channel_credential(
    home: Path,
    plugin_id: str,
    account: str,
    input_value: dict[str, Any],
) -> dict[str, Any]:
    home = Path(home)
    if not isinstance(input_value, dict):
        raise ValueError("Channel credential must be an object")
    plugin = _channel_plugin(home, plugin_id)
    channel = _channel_manifest(plugin) or {}
    fields = channel.get("fields")
    if not isinstance(fields, list) or not fields:
        keys = channel.get("credentialKeys")
        fields = [
            {"key": key, "label": key, "secret": True}
            for key in (keys if isinstance(keys, list) else [])
            if isinstance(key, str) and key
        ]
    if not fields:
        raise ValueError(f"Plugin {plugin_id} does not accept channel credentials")
    account = _account(account)
    config = plugin_settings.read(home, plugin)
    accounts = config.get("accounts")
    if not isinstance(accounts, dict) or account not in accounts:
        raise ValueError(f"Unknown channel account: {plugin_id}:{account}")
    next_value = dict(read_channel_credential(home, plugin_id, account))
    for field in fields:
        if not isinstance(field, dict) or not isinstance(field.get("key"), str):
            continue
        key = field["key"]
        label = str(field.get("label") or key)
        optional = bool(field.get("optional"))
        if key not in input_value:
            continue
        raw = input_value[key]
        if raw is None or raw == "":
            if optional:
                next_value.pop(key, None)
            continue
        if not isinstance(raw, str):
            raise ValueError(f"{label} must be a string")
        text = raw.strip()
        if not text:
            if optional:
                next_value.pop(key, None)
            continue
        next_value[key] = text
    for field in fields:
        if not isinstance(field, dict) or not isinstance(field.get("key"), str):
            continue
        if field.get("optional"):
            continue
        key = field["key"]
        value = next_value.get(key)
        if not isinstance(value, str) or not value:
            raise ValueError(f"{field.get('label') or key} is required")
    write_channel_credential(home, plugin_id, account, next_value)
    return {"plugin": plugin_id, "account": account, "configured": True}


def _cli_error(exc: Exception) -> str:
    message = str(exc)
    match = re.search(r"error:\s*([^\r\n]+)", message)
    return match.group(1) if match else message


def run_channel_cli(home: Path, plugin_id: str, op: str, args: dict[str, Any]) -> dict[str, Any]:
    _channel_plugin(home, plugin_id)
    try:
        output = plugins.run_cli(home, plugin_id, [op, json.dumps(args, ensure_ascii=False)])
    except plugin_registry.PluginError as exc:
        raise ValueError(_cli_error(exc)) from None
    try:
        value = json.loads(output or "{}")
    except json.JSONDecodeError as exc:
        raise ValueError(f"Plugin {plugin_id} returned invalid JSON: {exc}") from None
    if not isinstance(value, dict):
        raise ValueError(f"Plugin {plugin_id} returned an invalid response")
    return value


def verify_channel_account(home: Path, plugin_id: str, account: str) -> dict[str, Any]:
    home = Path(home)
    plugin = _channel_plugin(home, plugin_id)
    channel = _channel_manifest(plugin) or {}
    account = _account(account)
    config = plugin_settings.read(home, plugin)
    accounts = config.get("accounts")
    if not isinstance(accounts, dict) or account not in accounts:
        raise ValueError(f"Unknown channel account: {plugin_id}:{account}")
    result = run_channel_cli(home, plugin_id, "verify", {"account": account})
    title = _title_from_verify(_account_label(plugin), result)
    if title:
        _set_account_title(home, plugin, plugin_id, account, title)
    return result


def verify_and_bind_channel_account(home: Path, plugin_id: str, account: str, router: Any) -> dict:
    result = verify_channel_account(home, plugin_id, account)
    if result.get("ok") is not True:
        raise ValueError(result.get("error") or "Channel connection test failed")
    chat = cfg.find_chat(home, plugin_id, account)
    if chat is None:
        if router is None:
            raise ValueError("连接成功，但尚未创建 Chat。请启动实例后重新测试连接。")
        try:
            chat = router.create_chat(plugin_id, account)
        except ValueError as exc:
            # 首条入站消息或另一次连接测试可能刚刚绑定了同一账号。
            chat = cfg.find_chat(home, plugin_id, account)
            if chat is None:
                raise ValueError(f"连接成功，但创建 Chat 失败：{exc}") from exc
    return {**result, "boundChat": chat["id"]}


def refresh_channel_account(home: Path, plugin_id: str, account: str) -> dict[str, Any]:
    home = Path(home)
    plugin = _channel_plugin(home, plugin_id)
    channel = _channel_manifest(plugin) or {}
    account = _account(account)
    config = plugin_settings.read(home, plugin)
    accounts = config.get("accounts")
    if not isinstance(accounts, dict) or account not in accounts:
        raise ValueError(f"Unknown channel account: {plugin_id}:{account}")
    info = plugins.account_info(home, plugin_id, account)
    title = ""
    if isinstance(info, dict):
        title = _single_line(info.get("title")) or _single_line(info.get("name"))
    if not title:
        result = run_channel_cli(home, plugin_id, "verify", {"account": account})
        title = _title_from_verify(_account_label(plugin) or _single_line(channel.get("label")), result)
    if not title:
        raise ValueError(f"Unable to read account profile: {plugin_id}:{account}")
    _set_account_title(home, plugin, plugin_id, account, title)
    return {"plugin": plugin_id, "account": account, "title": title}


def _prune_login_sessions(directory: Path, now: float) -> None:
    for path in directory.glob("*.json"):
        try:
            expired = now - path.stat().st_mtime > LOGIN_TTL_S
        except FileNotFoundError:
            continue
        if expired:
            path.unlink(missing_ok=True)


def start_channel_login(home: Path, plugin_id: str, account: str) -> dict[str, Any]:
    home = Path(home)
    plugin = _channel_plugin(home, plugin_id)
    channel = _channel_manifest(plugin) or {}
    if channel.get("login") != "qr":
        raise ValueError(f"Plugin {plugin_id} does not support QR login")
    account = _account(account)
    config = plugin_settings.read(home, plugin)
    accounts = config.get("accounts")
    if not isinstance(accounts, dict) or account not in accounts:
        raise ValueError(f"Unknown channel account: {plugin_id}:{account}")
    started = run_channel_cli(home, plugin_id, "login-start", {"account": account})
    key = started.get("key")
    image = started.get("image")
    if not isinstance(key, str) or not key or not isinstance(image, str) or not image:
        raise ValueError(f"Plugin {plugin_id} returned an invalid QR login response")
    session_id = uuid.uuid4().hex
    directory = home / "runtime" / "channel-logins"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    _prune_login_sessions(directory, time.time())
    # Unique, private files preserve login keys across one-shot clients and runtime restarts.
    path = directory / f"{session_id}.json"
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as handle:
        json.dump({
            "home": str(home.resolve()),
            "plugin": plugin_id,
            "account": account,
            "key": key,
            "created": time.time(),
        }, handle)
    return {"session": session_id, "image": image}


def poll_channel_login(home: Path, session_id: str) -> dict[str, Any]:
    home = Path(home)
    if not isinstance(session_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", session_id):
        raise ValueError("Invalid channel login session")
    path = home / "runtime" / "channel-logins" / f"{session_id}.json"
    session = cfg.read_json(path, {})
    if not session or session.get("home") != str(home.resolve()):
        raise ValueError("Unknown channel login session")
    if time.time() - float(session.get("created") or 0) > LOGIN_TTL_S:
        path.unlink(missing_ok=True)
        return {"status": "expired"}
    plugin_id = str(session["plugin"])
    account = str(session["account"])
    key = str(session["key"])
    result = run_channel_cli(home, plugin_id, "login-poll", {"account": account, "key": key})
    if result.get("status") in ("done", "expired"):
        path.unlink(missing_ok=True)
    return result
