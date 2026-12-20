"""Generic local web workbench and trace viewer."""

from __future__ import annotations

import gzip
import json
import math
import os
import re
import sys
import threading
import time
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from . import local_channel
from . import credentials, pet_window, web_backend
from . import budget as wake_budget, channels as channel_accounts, compaction, config as cfg, plugin_registry, plugins, retention, viewertrace

WEB_DIR = Path(__file__).resolve().parents[1] / "web"
VIEWER_HTML = WEB_DIR / "viewer.html"
WEB_FILES = {
    "/pet": ("pet.html", "text/html; charset=utf-8"),
    "/pet.js": ("pet.js", "application/javascript; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
    "/workbench.css": ("workbench.css", "text/css; charset=utf-8"),
    "/panels.css": ("panels.css", "text/css; charset=utf-8"),
    "/viewer.css": ("viewer.css", "text/css; charset=utf-8"),
    "/md.js": ("md.js", "application/javascript; charset=utf-8"),
    "/backend.js": ("backend.js", "application/javascript; charset=utf-8"),
}
DEFAULT_CONVERSATION_ID = "default"
DEFAULT_LOCAL_ACCOUNT = "default"
DEFAULT_CONVERSATION_TITLE = "本地会话"
NEW_CONVERSATION_TITLE = "New conversation"
_VIEW_LOCK = threading.Lock()
_VIEW_CACHE: dict[str, Any] = {"home": None, "view": None, "at": 0.0}
_MODEL_CATALOG_LOCK = threading.Lock()
_MODEL_CATALOG_CACHE: dict[tuple[str, str, str, str, str], tuple[float, list[str] | None]] = {}
MODEL_CATALOG_TTL_S = 300
MODEL_CATALOG_ERROR_TTL_S = 15
TRACE_WINDOW_MARGIN_MS = 60_000
TRACE_SEND_TOOL_SUFFIX = ".send"


def _extract_conversation_id(value: Any) -> str | None:
    if not isinstance(value, dict):
        return None
    raw = value.get("conversation_id")
    return raw.strip() if isinstance(raw, str) and raw.strip() else None


def _workbench_text(delivery: Any) -> str:
    if not isinstance(delivery, dict):
        return ""
    message = delivery.get("message")
    if isinstance(message, dict) and isinstance(message.get("text"), str):
        return message["text"]
    return viewertrace._delivery_text(delivery)


def _conversations_path(home: Path) -> Path:
    return Path(home) / "runtime" / "conversations.json"


def _read_conversation_store(home: Path) -> dict[str, Any]:
    data = cfg.read_json(_conversations_path(home), {})
    if not isinstance(data, dict):
        data = {}
    accounts = data.get("accounts")
    if not isinstance(accounts, dict):
        accounts = {}
    deleted = data.get("deleted")
    if not isinstance(deleted, dict):
        deleted = {}
    return {"accounts": accounts, "deleted": deleted}


def _deleted_conversation_ids(store: dict[str, Any], account: str) -> set[str]:
    raw = store.get("deleted", {}).get(account)
    if not isinstance(raw, list):
        return set()
    return {item for item in raw if isinstance(item, str) and item}


def _account_conversation_items(store: dict[str, Any], account: str) -> list[dict[str, Any]]:
    raw_items = store.get("accounts", {}).get(account)
    items: list[dict[str, Any]] = []
    if not isinstance(raw_items, list):
        return items
    for raw in raw_items:
        if not isinstance(raw, dict):
            continue
        cid = raw.get("id")
        if not isinstance(cid, str) or not cid:
            continue
        created = raw.get("createdAt") if isinstance(raw.get("createdAt"), (int, float)) else 0
        updated = raw.get("updatedAt") if isinstance(raw.get("updatedAt"), (int, float)) else created
        items.append(
            {
                "id": cid,
                "title": str(raw.get("title") or NEW_CONVERSATION_TITLE),
                "createdAt": int(created),
                "updatedAt": int(updated),
            }
        )
    return items


def create_conversation(home: Path, account: str, title: str | None = None) -> dict[str, Any]:
    account = _identifier(account)
    if title is not None and not isinstance(title, str):
        raise ValueError("title must be a string")
    now_ms = int(time.time() * 1000)
    item = {
        "id": f"conv-{uuid.uuid4().hex[:12]}",
        "title": (title or "").strip()[:200] or NEW_CONVERSATION_TITLE,
        "createdAt": now_ms,
        "updatedAt": now_ms,
    }
    path = _conversations_path(home)
    with cfg.lock_for(path):
        store = _read_conversation_store(home)
        items = _account_conversation_items(store, account)
        items.append(item)
        store.setdefault("accounts", {})[account] = items
        cfg.write_json(path, store)
    return item


def delete_conversation(home: Path, account: str, conversation_id: str) -> dict[str, Any]:
    account = _identifier(account)
    if not isinstance(conversation_id, str):
        raise ValueError("conversationId must be a string")
    conversation_id = _identifier(conversation_id.strip())
    path = _conversations_path(home)
    with cfg.lock_for(path):
        store = _read_conversation_store(home)
        items = [
            item
            for item in _account_conversation_items(store, account)
            if item["id"] != conversation_id
        ]
        store.setdefault("accounts", {})[account] = items
        deleted = _deleted_conversation_ids(store, account)
        deleted.add(conversation_id)
        deleted_map = dict(store.get("deleted") or {})
        deleted_map[account] = sorted(deleted)
        store["deleted"] = deleted_map
        cfg.write_json(path, store)
    return {"id": conversation_id, "deleted": True}


def _clear_account_conversations(home: Path, account: str) -> None:
    path = _conversations_path(home)
    with cfg.lock_for(path):
        store = _read_conversation_store(home)
        accounts = store.get("accounts")
        if isinstance(accounts, dict):
            accounts = dict(accounts)
            accounts.pop(account, None)
            store["accounts"] = accounts
        deleted_map = store.get("deleted")
        if isinstance(deleted_map, dict):
            deleted_map = dict(deleted_map)
            deleted_map.pop(account, None)
            store["deleted"] = deleted_map
        cfg.write_json(path, store)


def _update_conversation(
    home: Path,
    account: str,
    conversation_id: str,
    *,
    title: str | None = None,
    updated_at: int | None = None,
) -> dict[str, Any] | None:
    account = _identifier(account)
    path = _conversations_path(home)
    with cfg.lock_for(path):
        store = _read_conversation_store(home)
        items = _account_conversation_items(store, account)
        target = None
        for item in items:
            if item["id"] == conversation_id:
                target = item
                break
        if target is None:
            return None
        changed = False
        if title is not None and title != target["title"]:
            target["title"] = title[:200]
            changed = True
        stamp = int(time.time() * 1000) if updated_at is None else int(updated_at)
        if stamp > target["updatedAt"]:
            target["updatedAt"] = stamp
            changed = True
        if changed:
            store.setdefault("accounts", {})[account] = items
            cfg.write_json(path, store)
        return dict(target)


def rename_conversation(home: Path, account: str, conversation_id: str, title: Any) -> dict[str, Any]:
    account = _identifier(account)
    if not isinstance(conversation_id, str):
        raise ValueError("conversationId must be a string")
    conversation_id = _identifier(conversation_id.strip())
    if not isinstance(title, str):
        raise ValueError("title must be a string")
    title = title.strip()[:200]
    if not title:
        raise ValueError("title is required")
    path = _conversations_path(home)
    now_ms = int(time.time() * 1000)
    with cfg.lock_for(path):
        store = _read_conversation_store(home)
        if conversation_id in _deleted_conversation_ids(store, account):
            raise ValueError(f"conversation was deleted: {conversation_id}")
        items = _account_conversation_items(store, account)
        for item in items:
            if item["id"] == conversation_id:
                item["title"] = title
                item["updatedAt"] = max(item["updatedAt"], now_ms)
                break
        else:
            items.append({"id": conversation_id, "title": title, "createdAt": now_ms, "updatedAt": now_ms})
        store.setdefault("accounts", {})[account] = items
        cfg.write_json(path, store)
    return {"id": conversation_id, "title": title}


def _conversation_title_from_text(text: str) -> str:
    line = next((part.strip() for part in str(text).splitlines() if part.strip()), "")
    if not line:
        return NEW_CONVERSATION_TITLE
    return line if len(line) <= 60 else line[:57].rstrip() + "…"


def _list_conversations(home: Path, account: str, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    store = _read_conversation_store(home)
    deleted = _deleted_conversation_ids(store, account)
    by_id: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for item in _account_conversation_items(store, account):
        if item["id"] in deleted:
            continue
        by_id[item["id"]] = {**item, "messageCount": 0, "running": False}
        order.append(item["id"])
    stats: dict[str, dict[str, Any]] = {}
    for message in messages:
        cid = message.get("conversation_id") or DEFAULT_CONVERSATION_ID
        if cid in deleted:
            continue
        entry = stats.setdefault(cid, {"count": 0, "min": None, "max": None, "firstUser": "", "running": False})
        entry["count"] += 1
        if message.get("status") == "running":
            entry["running"] = True
        at_ms = int(message.get("_at_ms") or 0)
        if at_ms > 0:
            entry["min"] = at_ms if entry["min"] is None else min(entry["min"], at_ms)
            entry["max"] = at_ms if entry["max"] is None else max(entry["max"], at_ms)
        if message.get("role") == "user" and not entry["firstUser"]:
            entry["firstUser"] = str(message.get("text") or "")
    for cid, entry in stats.items():
        if cid in by_id:
            item = by_id[cid]
            item["messageCount"] = entry["count"]
            item["running"] = entry["running"]
            if entry["max"] is not None:
                item["updatedAt"] = max(item["updatedAt"], entry["max"])
            if entry["min"] is not None and (not item["createdAt"] or entry["min"] < item["createdAt"]):
                item["createdAt"] = entry["min"]
        else:
            title = (
                DEFAULT_CONVERSATION_TITLE
                if cid == DEFAULT_CONVERSATION_ID
                else (_conversation_title_from_text(entry["firstUser"]) if entry["firstUser"] else NEW_CONVERSATION_TITLE)
            )
            now_ms = int(time.time() * 1000)
            item = {
                "id": cid,
                "title": title,
                "createdAt": int(entry["min"] or now_ms),
                "updatedAt": int(entry["max"] or now_ms),
                "messageCount": entry["count"],
                "running": entry["running"],
            }
            by_id[cid] = item
            order.append(cid)
    items = [by_id[cid] for cid in order]
    items.sort(key=lambda item: (item.get("updatedAt") or 0, item.get("createdAt") or 0), reverse=True)
    return items


def _identifier(value: Any) -> str:
    if not isinstance(value, str) or not cfg.ID_RE.fullmatch(value):
        raise ValueError(f"Invalid identifier: {value!r}")
    return value


def agent_settings_payload(home: Path, record: dict[str, Any]) -> dict[str, Any]:
    agent_id = str(record["id"])
    settings = cfg.agent_runtime_settings(home, agent_id, record=record)
    payload: dict[str, Any] = {
        "id": agent_id,
        "kind": record.get("kind"),
        "title": cfg.agent_title(record),
        "channel": record.get("channel"),
        "account": record.get("account"),
        "wakeEnabled": record.get("wake_enabled", True) is not False,
        "wakePrompt": str(record.get("wake_prompt") or ""),
    }
    payload.update(settings)
    return payload


def model_defaults_payload(home: Path) -> dict[str, Any]:
    config = cfg.read_config(home)
    routing = config.get("model_routing") if isinstance(config.get("model_routing"), dict) else {}
    roles = routing.get("roles") if isinstance(routing.get("roles"), dict) else {}
    global_model = cfg._model_name(config.get("model"))
    task_model = cfg._model_name(roles.get("task")) or global_model
    return {
        "chat": cfg._model_name(roles.get("chat")) or global_model,
        "task": task_model,
        "global": global_model,
    }


def clear_model_catalog_cache(home: Path | None = None) -> None:
    with _MODEL_CATALOG_LOCK:
        if home is None:
            _MODEL_CATALOG_CACHE.clear()
            return
        prefix = str(Path(home).resolve())
        for key in [key for key in _MODEL_CATALOG_CACHE if key[0] == prefix]:
            _MODEL_CATALOG_CACHE.pop(key, None)


def provider_model_candidates(home: Path, config: dict[str, Any]) -> list[str] | None:
    adapter = config.get("model_adapter")
    if not isinstance(adapter, str) or not adapter.strip():
        return None
    name = adapter.strip()
    provider = str(config.get("provider") or "openai-responses")
    api_base = str(config.get("api_base") or "")
    key_env = str(config.get("api_key_env") or "")
    cache_key = (str(Path(home).resolve()), name, provider, api_base, key_env)
    now = time.monotonic()
    with _MODEL_CATALOG_LOCK:
        cached = _MODEL_CATALOG_CACHE.get(cache_key)
        if cached is not None and cached[0] > now:
            return list(cached[1]) if cached[1] is not None else None
    models = plugins.model_catalog(home, name, {"provider": provider, "api_base": api_base, "api_key_env": key_env})
    ttl = MODEL_CATALOG_TTL_S if models is not None else MODEL_CATALOG_ERROR_TTL_S
    with _MODEL_CATALOG_LOCK:
        _MODEL_CATALOG_CACHE[cache_key] = (now + ttl, list(models) if models is not None else None)
    return models


def model_candidates(home: Path) -> list[str]:
    ordered: list[str] = []
    seen: set[str] = set()

    def add(value: Any) -> None:
        name = cfg._model_name(value)
        if name and name not in seen:
            seen.add(name)
            ordered.append(name)

    config = cfg.read_config(home)
    add(config.get("model"))
    routing = config.get("model_routing") if isinstance(config.get("model_routing"), dict) else {}
    roles = routing.get("roles") if isinstance(routing.get("roles"), dict) else {}
    for key in ("chat", "task"):
        add(roles.get(key))
    agents_map = routing.get("agents") if isinstance(routing.get("agents"), dict) else {}
    for value in agents_map.values():
        add(value)
    provider_models = provider_model_candidates(home, config)
    return provider_models if provider_models else ordered


def update_model_defaults(home: Path, payload: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("Model defaults must be an object")
    unknown = sorted(set(payload) - {"chat", "task"})
    if unknown:
        raise ValueError(f"Unsupported model defaults: {', '.join(unknown)}")
    if not payload:
        raise ValueError("Provide a chat or task default model")
    config = cfg.read_config(home)
    updated = dict(config)
    routing = config.get("model_routing")
    routing = dict(routing) if isinstance(routing, dict) else {"version": 1}
    if type(routing.get("version")) is not int:
        routing["version"] = 1
    roles = routing.get("roles")
    roles = dict(roles) if isinstance(roles, dict) else {}
    for key in ("chat", "task"):
        if key not in payload:
            continue
        raw = payload.get(key)
        if not isinstance(raw, str):
            raise ValueError(f"{key} default model must be a string")
        model = raw.strip()
        if not model or not cfg.MODEL_NAME_RE.fullmatch(model):
            raise ValueError("Invalid model name")
        roles[key] = model
    routing["roles"] = roles
    agents_map = routing.get("agents")
    if agents_map is None:
        routing["agents"] = {}
    elif not isinstance(agents_map, dict):
        raise ValueError("model_routing.agents must be an object")
    updated["model_routing"] = routing
    cfg.write_config(home, updated)
    return agent_configuration_payload(home)


def _last_agent_event_kind(path: Path) -> str:
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - 65536))
            chunk = handle.read().decode("utf-8", "replace")
    except OSError:
        return ""
    for line in reversed(chunk.splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict):
            return str(event.get("kind") or "")
    return ""


def _agent_mailbox_pending(home: Path, agent_id: str) -> bool:
    data = cfg.read_json(home / "runtime" / "agent-mailboxes.json", {})
    mailboxes = data.get("mailboxes") if isinstance(data, dict) else None
    items = mailboxes.get(agent_id) if isinstance(mailboxes, dict) else None
    return isinstance(items, list) and bool(items)


def task_agent_payload(home: Path, record: dict[str, Any]) -> dict[str, Any]:
    payload = agent_settings_payload(home, record)
    agent_id = str(record["id"])
    running = cfg.running_path(home, agent_id).exists()
    pending = _agent_mailbox_pending(home, agent_id)
    last_kind = _last_agent_event_kind(cfg.events_path(home, agent_id))
    payload["running"] = running
    payload["pending"] = pending
    payload["unfinished"] = running or pending or last_kind != "turn_end"
    return payload


def agent_configuration_payload(home: Path) -> dict[str, Any]:
    records = cfg.list_agent_records(home)
    chat_agents = [
        agent_settings_payload(home, record)
        for record in records
        if record.get("kind") == "chat"
    ]
    task_agents: list[dict[str, Any]] = []
    for record in records:
        if record.get("kind") == "task":
            item = task_agent_payload(home, record)
            if item["unfinished"]:
                task_agents.append(item)
    return {
        "chatAgents": chat_agents,
        "taskAgents": task_agents,
        "modelDefaults": model_defaults_payload(home),
        "modelCandidates": model_candidates(home),
    }


def update_agent_settings(home: Path, agent_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    unknown = set(payload) - {"model", "reasoningEffort", "wakeEnabled", "wakePrompt"}
    if unknown:
        raise ValueError(f"Unsupported agent settings: {', '.join(sorted(unknown))}")
    record = cfg.read_agent_record(home, agent_id)
    if record is None:
        raise ValueError(f"Unknown agent: {agent_id}")
    config = cfg.read_config(home)
    changed_config = False
    agent_settings = config.get("agent_settings")
    agent_settings = dict(agent_settings) if isinstance(agent_settings, dict) else {}
    per = agent_settings.get(agent_id)
    per = dict(per) if isinstance(per, dict) else {}

    if "model" in payload:
        raw_model = payload.get("model")
        if raw_model is not None and not isinstance(raw_model, str):
            raise ValueError("model must be a string")
        model = raw_model.strip() if isinstance(raw_model, str) else ""
        if model and not cfg.MODEL_NAME_RE.fullmatch(model):
            raise ValueError("Invalid model name")
        routing = config.get("model_routing")
        if model or isinstance(routing, dict):
            if isinstance(routing, dict):
                routing = dict(routing)
            else:
                routing = {"version": 1, "roles": {}, "agents": {}}
            if type(routing.get("version")) is not int:
                routing["version"] = 1
            agents_map = routing.get("agents")
            agents_map = dict(agents_map) if isinstance(agents_map, dict) else {}
            if model:
                agents_map[agent_id] = model
            else:
                agents_map.pop(agent_id, None)
            routing["agents"] = agents_map
            config["model_routing"] = routing
        changed_config = True

    if "reasoningEffort" in payload:
        raw_effort = payload["reasoningEffort"]
        if raw_effort is not None and not isinstance(raw_effort, str):
            raise ValueError("reasoningEffort must be a string")
        effort = raw_effort.strip() if isinstance(raw_effort, str) else ""
        if effort and effort not in cfg.REASONING_EFFORTS:
            raise ValueError("reasoningEffort must be low, medium or high")
        if effort:
            per["reasoning_effort"] = effort
        else:
            per.pop("reasoning_effort", None)
        changed_config = True

    if changed_config:
        if per:
            agent_settings[agent_id] = per
        else:
            agent_settings.pop(agent_id, None)
        if agent_settings:
            config["agent_settings"] = agent_settings
        else:
            config.pop("agent_settings", None)
        cfg.write_config(home, config)

    if "wakeEnabled" in payload:
        raw_wake = payload["wakeEnabled"]
        if not isinstance(raw_wake, bool):
            raise ValueError("wakeEnabled must be boolean")
        record = cfg.read_agent_record(home, agent_id) or record
        record["wake_enabled"] = raw_wake
        cfg.write_agent_record(home, record)

    if "wakePrompt" in payload:
        raw_prompt = payload["wakePrompt"]
        if not isinstance(raw_prompt, str):
            raise ValueError("wakePrompt must be a string")
        record = cfg.read_agent_record(home, agent_id) or record
        prompt = raw_prompt.strip()
        if prompt:
            record["wake_prompt"] = prompt
        else:
            record.pop("wake_prompt", None)
        cfg.write_agent_record(home, record)

    updated = cfg.read_agent_record(home, agent_id) or record
    return agent_settings_payload(home, updated)


def delete_agent(home: Path, agent_id: str, router: Any = None) -> dict[str, Any]:
    agent_id = _identifier(agent_id)
    record = cfg.read_agent_record(home, agent_id)
    if record is None:
        raise ValueError(f"Unknown agent: {agent_id}")
    kind = record.get("kind")
    if kind not in ("chat", "task"):
        raise ValueError(f"Only Chat and Task agents can be deleted: {agent_id}")
    if router is not None and hasattr(router, "delete_agent"):
        router.delete_agent(agent_id)
    else:
        if cfg.running_path(home, agent_id).exists():
            raise ValueError(f"Agent {agent_id} is running; wait until its current turn ends before deleting")
        cfg.delete_agent(home, agent_id)
    if kind == "chat" and record.get("channel") == "local":
        account = record.get("account")
        if isinstance(account, str) and account.strip():
            account = account.strip()
            _clear_account_conversations(home, account)
            local_channel.clear(home, account, agent_id)
    configuration = agent_configuration_payload(home)
    active_chat = cfg.find_chat(home, "local", DEFAULT_LOCAL_ACCOUNT)
    return {
        "deleted": agent_id,
        "agent": record,
        **configuration,
        "activeAgent": agent_settings_payload(home, active_chat) if active_chat is not None else None,
        "runtime": runtime_settings_payload(home),
    }


def runtime_settings_payload(home: Path) -> dict[str, Any]:
    config = cfg.read_config(home)
    wake = wake_budget.settings(config.get("budget", {}))
    compaction_cfg = config.get("compaction") if isinstance(config.get("compaction"), dict) else {}
    threshold = compaction_cfg.get("threshold_tokens")
    reserve = compaction_cfg.get("reserve_tokens")
    keep_recent = compaction_cfg.get("keep_recent_tokens")
    compaction_view = {
        "enabled": compaction_cfg.get("enabled", compaction.DEFAULTS["enabled"]) is True,
        "thresholdTokens": threshold if type(threshold) is int and threshold > 0 else None,
        "reserveTokens": reserve if type(reserve) is int and reserve >= 0 else compaction.DEFAULTS["reserve_tokens"],
        "keepRecentTokens": (
            keep_recent
            if type(keep_recent) is int and keep_recent >= 0
            else compaction.DEFAULTS["keep_recent_tokens"]
        ),
    }
    context_window = config.get("context_window")
    max_output = config.get("max_output_tokens")
    warning_percent = config.get("context_warning_percent")
    if not (type(warning_percent) is int and 0 <= warning_percent <= 100):
        warning_percent = compaction.CONTEXT_WARNING_PERCENT_DEFAULT
    return {
        "wake": wake,
        "compaction": compaction_view,
        "retention": retention.settings(config),
        "taskArchiveGraceHours": cfg.task_archive_grace_hours(config),
        "contextWindow": context_window if type(context_window) is int and context_window > 0 else None,
        "maxOutputTokens": max_output if type(max_output) is int and max_output > 0 else None,
        "contextWarningPercent": warning_percent,
    }


def update_runtime_settings(home: Path, payload: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("Runtime settings must be an object")
    config = cfg.read_config(home)
    updated = dict(config)

    if "wake" in payload:
        patch = payload.get("wake")
        if not isinstance(patch, dict):
            raise ValueError("wake settings must be an object")
        budget = dict(config.get("budget")) if isinstance(config.get("budget"), dict) else {}
        unknown = set(patch) - {"enabled", "target", *wake_budget.NUMERIC_DEFAULTS}
        if unknown:
            raise ValueError(f"Unsupported wake settings: {', '.join(sorted(unknown))}")
        if "enabled" in patch:
            if not isinstance(patch.get("enabled"), bool):
                raise ValueError("wake.enabled must be boolean")
            budget["enabled"] = patch["enabled"]
        for key in wake_budget.NUMERIC_DEFAULTS:
            if key in patch:
                budget[key] = patch[key]
        if "target" in patch:
            raw_target = patch.get("target")
            if raw_target is None or raw_target == "":
                budget.pop("target", None)
            elif isinstance(raw_target, str):
                target = raw_target.strip()
                if not target:
                    budget.pop("target", None)
                elif not target.startswith("agent:"):
                    raise ValueError("wake.target must be a chat agent address")
                else:
                    target_id = target[len("agent:"):]
                    target_record = cfg.read_agent_record(home, target_id)
                    if target_record is None or target_record.get("kind") != "chat":
                        raise ValueError(f"Unknown chat agent target: {target}")
                    budget["target"] = target
            else:
                raise ValueError("wake.target must be a string")
        wake_budget.settings(budget)
        updated["budget"] = budget

    if "compaction" in payload:
        patch = payload.get("compaction")
        if not isinstance(patch, dict):
            raise ValueError("compaction settings must be an object")
        comp = dict(config.get("compaction")) if isinstance(config.get("compaction"), dict) else {}
        if "enabled" in patch:
            if not isinstance(patch.get("enabled"), bool):
                raise ValueError("compaction.enabled must be boolean")
            comp["enabled"] = patch["enabled"]
        if "thresholdTokens" in patch:
            raw_threshold = patch.get("thresholdTokens")
            if raw_threshold is None or raw_threshold == "":
                comp["threshold_tokens"] = None
            elif type(raw_threshold) is int and raw_threshold > 0:
                comp["threshold_tokens"] = raw_threshold
            else:
                raise ValueError("compaction.thresholdTokens must be a positive integer")
        for key, target_key in (("reserveTokens", "reserve_tokens"), ("keepRecentTokens", "keep_recent_tokens")):
            if key in patch:
                raw_value = patch.get(key)
                if type(raw_value) is not int or raw_value < 0:
                    raise ValueError(f"compaction.{key} must be a non-negative integer")
                comp[target_key] = raw_value
        compaction.validate(comp)
        updated["compaction"] = comp

    if "retention" in payload:
        patch = payload.get("retention")
        if not isinstance(patch, dict):
            raise ValueError("retention settings must be an object")
        unknown = set(patch) - {"traceDays", "outputsDays", "archiveDays", "maxHomeGb"}
        if unknown:
            raise ValueError(f"Unsupported retention settings: {', '.join(sorted(unknown))}")
        retention_cfg = (
            dict(config.get("retention")) if isinstance(config.get("retention"), dict) else {}
        )
        for key, target_key in (
            ("traceDays", "trace_days"),
            ("outputsDays", "outputs_days"),
            ("archiveDays", "archive_days"),
        ):
            if key in patch:
                value = patch[key]
                if type(value) is not int or value <= 0:
                    raise ValueError(f"retention.{key} must be a positive integer")
                retention_cfg[target_key] = value
        if "maxHomeGb" in patch:
            value = patch["maxHomeGb"]
            if (
                type(value) not in (int, float)
                or isinstance(value, bool)
                or not math.isfinite(float(value))
                or float(value) <= 0
            ):
                raise ValueError("retention.maxHomeGb must be a positive number")
            retention_cfg["max_home_gb"] = value
        updated["retention"] = retention_cfg

    if "taskArchiveGraceHours" in payload:
        raw_grace = payload.get("taskArchiveGraceHours")
        if raw_grace is None or raw_grace == "":
            updated.pop("task_archive_grace_hours", None)
        elif (
            type(raw_grace) in (int, float)
            and not isinstance(raw_grace, bool)
            and math.isfinite(float(raw_grace))
            and float(raw_grace) >= 0
        ):
            updated["task_archive_grace_hours"] = raw_grace
        else:
            raise ValueError("taskArchiveGraceHours must be a non-negative number")

    if "contextWindow" in payload:
        raw_window = payload.get("contextWindow")
        if raw_window is None or raw_window == "":
            updated.pop("context_window", None)
        elif type(raw_window) is int and raw_window > 0:
            updated["context_window"] = raw_window
        else:
            raise ValueError("contextWindow must be a positive integer")

    if "maxOutputTokens" in payload:
        raw_output = payload.get("maxOutputTokens")
        if raw_output is None or raw_output == "":
            updated.pop("max_output_tokens", None)
        elif type(raw_output) is int and raw_output > 0:
            updated["max_output_tokens"] = raw_output
        else:
            raise ValueError("maxOutputTokens must be a positive integer")

    if "contextWarningPercent" in payload:
        raw_warning = payload.get("contextWarningPercent")
        if raw_warning is None or raw_warning == "":
            updated.pop("context_warning_percent", None)
        elif type(raw_warning) is int and 0 <= raw_warning <= 100:
            updated["context_warning_percent"] = raw_warning
        else:
            raise ValueError("contextWarningPercent must be an integer between 0 and 100")

    cfg.write_config(home, updated)
    return runtime_settings_payload(home)


def _iso(ms: int) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ms / 1000))


def _channel_source_matches(source: Any, channel: str, account: str) -> bool:
    if not isinstance(source, str) or not source or not channel or not account:
        return False
    prefix = f"channel:{channel}:{account}"
    return source == prefix or source.startswith(prefix + ":")


def _chat_outbox_messages(
    home: Path, channel: str, account: str
) -> list[dict[str, Any]]:
    if not channel or not account:
        return []
    prefix = f"channel:{channel}:{account}"
    result: list[dict[str, Any]] = []
    if channel != "local":
        return []
    for record in local_channel.replies(home):
        if not isinstance(record, dict):
            continue
        target = record.get("target")
        if not isinstance(target, str) or (target != prefix and not target.startswith(prefix + ":")):
            continue
        text = record["message"]["text"]
        if not text.strip():
            continue
        at_ms = record.get("at")
        if type(at_ms) is not int or at_ms <= 0:
            continue
        conversation_id = _extract_conversation_id(record["message"]) or DEFAULT_CONVERSATION_ID
        result.append(
            {
                "id": f"outbox:{channel}:{account}:{record['id']}",
                "role": "assistant",
                "text": text,
                "at": _iso(at_ms) if at_ms else "",
                "status": "done",
                "conversation_id": conversation_id,
                "_at_ms": at_ms,
            }
        )
    result.sort(key=lambda item: item["_at_ms"])
    return result


def _collect_messages(
    home: Path,
    agent_id: str,
    *,
    channel: str | None = None,
    account: str | None = None,
) -> list[dict[str, Any]]:
    record = cfg.read_agent_record(home, agent_id)
    if channel is None:
        channel = str(record.get("channel") or "") if isinstance(record, dict) else ""
    if account is None:
        account = str(record.get("account") or "") if isinstance(record, dict) else ""
    channel = channel or ""
    account = account or ""
    events = cfg.read_jsonl(cfg.events_path(home, agent_id))
    turns = viewertrace.parse_turns(events, agent_id)
    result = _chat_outbox_messages(home, channel, account)
    running = viewertrace.agent_running(home, agent_id)
    for turn in turns:
        raw_status = str(turn.get("raw_status") or "")
        if turn["end_ms"] is None:
            status = "running" if running else "error"
        elif raw_status in ("error", "context_full", "stopped_usage_limit", "stopped_refusal"):
            status = "error"
        else:
            status = "done"
        at = _iso(turn["start_ms"])
        for input_index, delivery in enumerate(turn.get("inputs") or []):
            if not isinstance(delivery, dict):
                continue
            if not _channel_source_matches(delivery.get("source"), channel, account):
                continue
            text = _workbench_text(delivery)
            if not text:
                continue
            created_ms = viewertrace._ms(delivery.get("created_at")) or int(turn.get("start_ms") or 0)
            conversation_id = _extract_conversation_id(delivery.get("message")) or DEFAULT_CONVERSATION_ID
            result.append(
                {
                    "id": f"{turn['id']}:user:{input_index}",
                    "delivery_id": delivery.get("id"),
                    "role": "user",
                    "text": text,
                    "at": _iso(created_ms) if created_ms else at,
                    "status": status,
                    "conversation_id": conversation_id,
                    "_at_ms": created_ms,
                }
            )
    result.sort(key=lambda item: (not bool(item.get("_at_ms")), int(item.get("_at_ms") or 0)))
    return result


def workbench_messages(
    home: Path,
    agent_id: str,
    *,
    channel: str | None = None,
    account: str | None = None,
    conversation_id: str | None = None,
) -> list[dict[str, Any]]:
    messages = _collect_messages(home, agent_id, channel=channel, account=account)
    if conversation_id is not None:
        messages = [item for item in messages if item.get("conversation_id") == conversation_id]
    return [
        {key: value for key, value in item.items() if key != "_at_ms"}
        for item in messages
    ]


def read_view(home: Path) -> dict[str, Any]:
    home = Path(home)
    with _VIEW_LOCK:
        cached = _VIEW_CACHE.get("view")
        if (
            isinstance(cached, dict)
            and _VIEW_CACHE.get("home") == str(home)
            and time.time() - float(_VIEW_CACHE.get("at") or 0) < 1.0
        ):
            return cached
        build = viewertrace.build_view(home)
        _VIEW_CACHE.update({"home": str(home), "view": build, "at": time.time()})
        return build


def trace_window(query: dict[str, list[str]], generated_at: int) -> tuple[int, int] | None:
    if "start" in query or "end" in query:
        try:
            start, end = int(query["start"][0]), int(query["end"][0])
        except (KeyError, ValueError):
            raise ValueError("start and end must both be millisecond timestamps") from None
        if start >= end or "minutes" in query:
            raise ValueError("use either minutes or a range with start < end")
        return start, end
    raw = (query.get("minutes") or [""])[0]
    if not raw:
        return None
    try:
        minutes = int(raw)
    except ValueError:
        raise ValueError("minutes must be a positive integer") from None
    if minutes < 1 or minutes > 10080:
        raise ValueError("minutes must be between 1 and 10080")
    return generated_at - minutes * 60_000 - TRACE_WINDOW_MARGIN_MS, generated_at


def _turn_in_window(turn: Any, window: tuple[int, int], generated_at: int) -> bool:
    if not isinstance(turn, dict):
        return False
    start = int(turn.get("startedAt") or 0)
    end = int(turn.get("completedAt") or generated_at)
    return end >= window[0] and start <= window[1]


def trace_snapshot_payload(view: dict[str, Any], window: tuple[int, int] | None) -> dict[str, Any]:
    snapshot = view["snapshot"]
    if window is None:
        return snapshot
    generated_at = int(view.get("generatedAt") or 0)
    state = snapshot.get("state") or {}
    messages = state.get("messages") or {}
    kept: dict[str, Any] = {}
    for message_id, message in messages.items():
        if not isinstance(message, dict):
            continue
        times = [
            int(message[key])
            for key in ("createdAt", "sentAt", "deliveredAt", "readAt")
            if isinstance(message.get(key), (int, float))
        ]
        if any(window[0] <= at <= window[1] for at in times):
            kept[message_id] = message
    turns = state.get("turns") or {}
    kept_turns = {
        turn_id: turn
        for turn_id, turn in turns.items()
        if _turn_in_window(turn, window, generated_at)
    }
    windowed = dict(snapshot)
    windowed["state"] = {**state, "messages": kept, "turns": kept_turns}
    return windowed


def trace_steps_payload(view: dict[str, Any], window: tuple[int, int] | None) -> dict[str, Any]:
    steps = view["steps"]
    generated_at = int(view.get("generatedAt") or 0)
    kept_turn_ids: dict[str, set[str]] = {}
    if window is not None:
        turns = (view.get("snapshot", {}).get("state", {}).get("turns") or {})
        for turn_id, turn in turns.items():
            if _turn_in_window(turn, window, generated_at):
                line_id = str(turn.get("lineId") or "")
                if line_id:
                    kept_turn_ids.setdefault(line_id, set()).add(str(turn_id))
    lines: dict[str, list[dict[str, Any]]] = {}
    for line_id, line_steps in (steps.get("lines") or {}).items():
        kept: list[dict[str, Any]] = []
        for step in line_steps:
            start = int(step.get("start") or 0)
            end = generated_at if step.get("status") == "running" else int(step.get("end") or 0)
            if window is not None:
                step_id = str(step.get("id") or "")
                turn_id = step_id.rsplit(":call-", 1)[0] if ":call-" in step_id else ""
                if start > window[1] or (end < window[0] and turn_id not in kept_turn_ids.get(line_id, set())):
                    continue
            tools = []
            for tool in step.get("tools") or []:
                if not isinstance(tool, dict):
                    continue
                name = str(tool.get("name") or "")
                if name.endswith(TRACE_SEND_TOOL_SUFFIX):
                    tools.append(tool)
                    continue
                light: dict[str, Any] = {"name": name, "start": tool.get("start")}
                if "end" in tool:
                    light["end"] = tool["end"]
                if "ok" in tool:
                    light["ok"] = tool["ok"]
                tools.append(light)
            item = {key: value for key, value in step.items() if key not in ("text", "reasoning", "tools")}
            item["tools"] = tools
            kept.append(item)
        lines[line_id] = kept
    return {"generatedAt": view["generatedAt"], "lines": lines, "errors": steps.get("errors") or {}}


def submit_chat(
    home: Path,
    router: Any,
    account: str,
    message: str,
    conversation_id: str | None = None,
    new_conversation: bool = False,
) -> dict[str, Any]:
    if router is None:
        raise ValueError("Runtime router is unavailable")
    account = _identifier(account)
    chat = cfg.find_chat(home, "local", account)
    if new_conversation:
        conversation_id = create_conversation(home, account, _conversation_title_from_text(message))["id"]
    elif conversation_id is None:
        messages = (
            _collect_messages(home, str(chat["id"]), channel="local", account=account)
            if chat is not None
            else []
        )
        conversations = _list_conversations(home, account, messages)
        if conversations:
            conversation_id = conversations[0]["id"]
        else:
            conversation_id = create_conversation(home, account, _conversation_title_from_text(message))["id"]
    else:
        conversation_id = _identifier(conversation_id.strip())
    store = _read_conversation_store(home)
    if conversation_id in _deleted_conversation_ids(store, account):
        raise ValueError(f"conversation was deleted: {conversation_id}")
    stored = next(
        (
            item
            for item in _account_conversation_items(store, account)
            if item["id"] == conversation_id
        ),
        None,
    )
    if stored is not None:
        new_title = None
        if stored["title"] in ("", NEW_CONVERSATION_TITLE, "新建会话"):
            new_title = _conversation_title_from_text(message)
        _update_conversation(
            home,
            account,
            conversation_id,
            title=new_title,
            updated_at=int(time.time() * 1000),
        )
    result = router.receive_external(
        "local",
        account,
        peer="viewer",
        message={"text": message, "conversation_id": conversation_id},
    )
    return {**result, "conversationId": conversation_id}


def workbench(
    home: Path,
    router: Any,
    account: str,
    conversation_id: str | None = None,
    instance: Any = None,
) -> dict[str, Any]:
    account = _identifier(account)
    chat = cfg.find_chat(home, "local", account)
    messages_all = (
        _collect_messages(
            home,
            str(chat["id"]),
            channel=str(chat.get("channel") or "local"),
            account=account,
        )
        if chat is not None
        else []
    )
    conversations = _list_conversations(home, account, messages_all)
    selected = None
    if conversation_id:
        try:
            wanted = _identifier(conversation_id)
        except ValueError:
            wanted = ""
        if wanted:
            selected = next((item for item in conversations if item["id"] == wanted), None)
    if selected is None:
        selected = conversations[0] if conversations else None
    visible = [
        {key: value for key, value in item.items() if key != "_at_ms"}
        for item in messages_all
        if selected is not None and item.get("conversation_id") == selected["id"]
    ]
    configuration = agent_configuration_payload(home)
    return {
        "generatedAt": int(time.time() * 1000),
        "chat": {
            "account": account,
            "line": chat["id"] if chat is not None else None,
            "conversationId": selected["id"] if selected is not None else None,
            "title": selected["title"] if selected is not None else NEW_CONVERSATION_TITLE,
            "messages": visible,
        },
        "nativePet": bool(pet_window.executable(home)),
        "conversations": conversations,
        "activeAgent": agent_settings_payload(home, chat) if chat is not None else None,
        **configuration,
        "runtime": runtime_settings_payload(home),
        "modelCredential": credentials.model_credential_status(home),
        "plugins": plugin_registry.plugin_inventory(home),
        "channels": channel_accounts.channel_inventory(home),
        "instance": (
            {"available": True, "state": instance.status()}
            if instance is not None
            else {"available": False, "state": "running"}
        ),
    }


def _read_body(handler: BaseHTTPRequestHandler) -> dict[str, Any]:
    length = int(handler.headers.get("content-length") or "0")
    if length > 64 * 1024:
        raise ValueError("Request body is too large")
    raw = handler.rfile.read(length).decode("utf-8") if length > 0 else ""
    try:
        value = json.loads(raw or "{}")
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON: {exc}") from None
    if not isinstance(value, dict):
        raise ValueError("Request body must be an object")
    return value


def pet_messages(home: Path, account: str, conversation: str) -> dict:
    chat = cfg.find_chat(home, "local", account)
    rows = _collect_messages(home, chat["id"]) if chat else []
    conversations = _list_conversations(home, account, rows)
    cid = conversation or (conversations[0]["id"] if conversations else "")
    visible = [r for r in rows if r["conversation_id"] == cid] if any(
        c["id"] == cid for c in conversations) else []
    return {"line": chat["id"] if chat else None, "conversationId": cid,
            "working": any(r["status"] == "running" and r["role"] == "user" for r in visible),
            "messages": [{k: r[k] for k in ("id", "role", "text", "delivery_id") if k in r}
                         for r in visible[-100:]]}


def start_viewer(
    home: Path,
    port: int = 8812,
    host: str = "127.0.0.1",
    router: Any = None,
    instance: Any = None,
    *, management_only: bool = False,
) -> ThreadingHTTPServer:
    home = Path(home)
    selection = None if management_only else web_backend.Selection(home)
    credentials.load_credentials(home)
    media = {f.stem: f for f in (WEB_DIR / "pet-media").glob("*.webm")}
    media_names = sorted(media)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *values: Any) -> None:
            sys.stderr.write("[viewer] " + (fmt % values) + "\n")

        def _send_bytes(self, status: int, body: bytes, content_type: str, cache: str = "no-store") -> None:
            compressed = len(body) >= 512 and "gzip" in (self.headers.get("accept-encoding") or "").lower()
            if compressed:
                body = gzip.compress(body, compresslevel=5)
            self.send_response(status)
            self.send_header("content-type", content_type)
            self.send_header("cache-control", cache)
            if hasattr(self, "target"):
                self.send_header("X-MFH-Target", self.target)
            if compressed:
                self.send_header("content-encoding", "gzip")
                self.send_header("vary", "accept-encoding")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_json(self, status: int, payload: Any) -> None:
            if selection and hasattr(self, "target") and self.command == "GET":
                current = selection.snapshot()[0]
                if current != self.target:
                    self.target = current
                    status, payload = 409, {"error": "The selected instance has changed"}
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self._send_bytes(status, raw, "application/json; charset=utf-8")

        def _handle(self, method: str) -> None:
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path
            try:
                if method == "GET" and path in ("/", "/index.html", "/pet"):
                    html = (WEB_DIR / "pet.html" if path == "/pet" else VIEWER_HTML).read_bytes()
                    target = ""
                    if selection:
                        with selection.lock:
                            target = selection.snapshot()[0]
                            html = html.replace(b'__MFH_SCOPE__', selection.scope.encode())
                    self._send_bytes(200, html.replace(b'__MFH_TARGET__', target.encode()), "text/html; charset=utf-8")
                    return
                if method == "GET" and path in WEB_FILES:
                    filename, content_type = WEB_FILES[path]
                    self._send_bytes(200, (WEB_DIR / filename).read_bytes(), content_type)
                    return
                result: Any
                if self.headers.get('X-MFH-Home') and urllib.parse.unquote(self.headers['X-MFH-Home']) != str(home):
                    self._send_json(409, {"error": "Instance directory mismatch"})
                    return
                if selection and path.startswith('/api/') and path != '/api/pet/actions':
                    admin = path == '/api/backends' or path.startswith('/api/backends/')
                    with selection.lock:
                        self.target, active = selection.snapshot()
                        supplied = self.headers.get('X-MFH-Target')
                        if active and self.headers.get('X-MFH-Home'):
                            self._send_json(409, {'error': 'This endpoint selects another backend; connect to the instance manager'})
                            return
                        local_host = urllib.parse.urlsplit('//' + self.headers.get('Host', '')).hostname in {
                            'localhost', '127.0.0.1', '::1'}
                        if (active or admin) and not local_host:
                            self._send_json(403, {'error': 'Backend selection requires the local workbench'})
                            return
                        if ((supplied is not None and supplied != self.target) or
                                (not supplied and method != 'GET' and (active or admin or selection.changed))):
                            self._send_json(409, {'error': 'The selected instance has changed'})
                            return
                        if admin:
                            if path == '/api/backends' and method == 'GET':
                                self._send_json(200, selection.inventory())
                                return
                            match = re.fullmatch(r'/api/backends/([\w-]+)/(enabled|config)', path)
                            if method != 'PUT' or not match:
                                self._send_json(404, {'error': 'Unknown backend operation'})
                                return
                            name, action = match.groups()
                            p = plugin_registry.get_plugin(home, name)
                            if not p or p['kind'] != 'backend':
                                raise ValueError('Unknown local backend')
                            value = _read_body(self).get(action)
                            if action == 'enabled' and isinstance(value, bool):
                                result = plugin_registry.set_plugin_enabled(home, name, value)
                            elif action == 'config' and isinstance(value, dict):
                                result = plugin_registry.set_plugin_config(home, name, value)
                            else:
                                raise ValueError('Invalid backend settings')
                            self.target = selection.snapshot()[0]
                            self._send_json(200, result)
                            return
                    if active and path != '/api/pet/open':
                        if len(active) != 1:
                            self._send_json(409, {'error': 'Multiple backends enabled; disable all but one'})
                            return
                        # 只转发实例 API，应用入口与目录完全来自本机插件配置。
                        if not re.fullmatch(r'/api/(?:[\w-]+/)*[\w-]+', path):
                            raise ValueError('Invalid instance API path')
                        body = _read_body(self) if method in ('POST', 'PUT') else None
                        try:
                            result = web_backend.forward(*active[0], method, self.path, body)
                        except Exception as exc:
                            self._send_json(502, {'error': str(exc)})
                            return
                        if method == 'GET' and path == '/api/workbench':
                            backends = selection.inventory()['plugins']
                            ids = {p['id'] for p in backends}
                            result['plugins'] = backends + [p for p in result['plugins']
                                if p['id'] not in ids and p['kind'] != 'backend']
                            result['nativePet'] = bool(pet_window.executable(home))
                            result['backendLabel'] = active[0][1].get('box') or active[0][0]['id']
                        self._send_json(200, result)
                        return
                if method == "GET" and path == "/api/pet/actions":
                    result = [{"name": name, "url": f"pet-media/{index}"} for index, name in enumerate(media_names)]
                elif method == "GET" and path.startswith("/pet-media/"):
                    key = path[len("/pet-media/"):]
                    index = int(key) if key.isdigit() else -1
                    clip = media[media_names[index]] if 0 <= index < len(media_names) else None
                    if clip is None:
                        self.send_error(404)
                    else:
                        data = clip.read_bytes()
                        self.send_response(200)
                        self.send_header("Content-Type", "video/webm")
                        self.send_header("Content-Length", str(len(data)))
                        self.send_header("Cache-Control", "private, max-age=86400")
                        self.end_headers()
                        self.wfile.write(data)
                    return
                elif method == "GET" and path == "/api/pet/status":
                    state = instance.status() if instance else ("running" if router else "stopped")
                    result = router.pet_status() if state == "running" else {"active": []}
                    result.update(state=state, controllable=instance is not None)
                elif method == "GET" and path == "/api/pet/messages":
                    query = urllib.parse.parse_qs(parsed.query)
                    account = _identifier((query.get("account") or [DEFAULT_LOCAL_ACCOUNT])[0])
                    result = pet_messages(home, account, (query.get("conversation") or [""])[0])
                elif method == "POST" and path == "/api/pet/open":
                    body = _read_body(self)
                    result = pet_window.launch(home, self, _identifier(body.get("account", DEFAULT_LOCAL_ACCOUNT)),
                                               _identifier(body["conversation"]) if body.get("conversation") else "",
                                               body.get("draft") is True)
                elif method == "GET" and path == "/healthz":
                    result = {"ok": True, "home": str(home), "pid": os.getpid()}
                elif method == "POST" and path == "/api/instance/start":
                    if instance is None:
                        raise ValueError("Instance control is unavailable")
                    result = {"available": True, "state": instance.start()}
                elif method == "POST" and path == "/api/instance/stop":
                    if instance is None:
                        raise ValueError("Instance control is unavailable")
                    result = {"available": True, "state": instance.stop()}
                elif method == "GET" and path == "/api/workbench":
                    query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
                    account = (query.get("account") or [DEFAULT_LOCAL_ACCOUNT])[0]
                    conversation = (query.get("conversation") or [""])[0] or None
                    result = workbench(home, router, account, conversation, instance=instance)
                elif method == "POST" and path == "/api/conversations":
                    body = _read_body(self)
                    account = _identifier(
                        body.get("account") if isinstance(body.get("account"), str) else DEFAULT_LOCAL_ACCOUNT
                    )
                    title = body.get("title")
                    result = {"conversation": create_conversation(home, account, title)}
                elif method == "PUT" and re.fullmatch(r"/api/conversations/[^/]+", path):
                    query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
                    account = _identifier((query.get("account") or [DEFAULT_LOCAL_ACCOUNT])[0])
                    conversation_id = urllib.parse.unquote(path.split("/")[3])
                    body = _read_body(self)
                    result = rename_conversation(home, account, conversation_id, body.get("title"))
                elif method == "DELETE" and re.fullmatch(r"/api/conversations/[^/]+", path):
                    query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
                    account = _identifier((query.get("account") or [DEFAULT_LOCAL_ACCOUNT])[0])
                    conversation_id = urllib.parse.unquote(path.split("/")[3])
                    result = delete_conversation(home, account, conversation_id)
                elif method == "DELETE" and re.fullmatch(r"/api/agents/[^/]+", path):
                    agent_id = _identifier(urllib.parse.unquote(path.split("/")[3]))
                    result = delete_agent(home, agent_id, router=router)
                    if router is not None and hasattr(router, "request_budget_poll"):
                        router.request_budget_poll()
                elif method == "POST" and path == "/api/chat":
                    body = _read_body(self)
                    account = _identifier(
                        body.get("account") if isinstance(body.get("account"), str) else DEFAULT_LOCAL_ACCOUNT
                    )
                    text = body.get("text")
                    if not isinstance(text, str) or not text.strip():
                        raise ValueError("Chat text is required")
                    raw_conversation = body.get("conversationId")
                    if raw_conversation is not None and not isinstance(raw_conversation, str):
                        raise ValueError("conversationId must be a string")
                    new_conversation = body.get("newConversation") is True
                    result = submit_chat(home, router, account, text, raw_conversation or None, new_conversation)
                elif method == "PUT" and path == "/api/model/credential":
                    body = _read_body(self)
                    value = body.get("value")
                    if not isinstance(value, str):
                        raise ValueError("Model credential must be a string")
                    result = credentials.set_model_credential(home, value)
                    clear_model_catalog_cache(home)
                elif method == "PUT" and re.fullmatch(r"/api/agents/[^/]+/settings", path):
                    agent_id = _identifier(urllib.parse.unquote(path.split("/")[3]))
                    body = _read_body(self)
                    updated_agent = update_agent_settings(home, agent_id, body)
                    if (
                        router is not None
                        and "wakeEnabled" in body
                        and hasattr(router, "request_budget_poll")
                    ):
                        router.request_budget_poll()
                    result = {"agent": updated_agent}
                elif method == "PUT" and path == "/api/settings/runtime":
                    body = _read_body(self)
                    runtime = update_runtime_settings(home, body)
                    if router is not None and "wake" in body and hasattr(router, "request_budget_poll"):
                        router.request_budget_poll()
                    if router is not None and "retention" in body and hasattr(router, "request_retention"):
                        router.request_retention()
                    result = {"runtime": runtime}
                elif method == "PUT" and path == "/api/settings/model-defaults":
                    body = _read_body(self)
                    result = update_model_defaults(home, body)
                elif method == "PUT" and re.fullmatch(r"/api/plugins/[^/]+/enabled", path):
                    name = _identifier(urllib.parse.unquote(path.split("/")[3]))
                    if selection and (plugin_registry.get_plugin(home, name) or {}).get('kind') == 'backend':
                        raise ValueError('Use the local backend controls')
                    body = _read_body(self)
                    enabled = body.get("enabled")
                    if not isinstance(enabled, bool):
                        raise ValueError("enabled must be boolean")
                    result = plugin_registry.set_plugin_enabled(home, name, enabled)
                elif method == "PUT" and re.fullmatch(r"/api/plugins/[^/]+/config", path):
                    name = _identifier(urllib.parse.unquote(path.split("/")[3]))
                    if selection and (plugin_registry.get_plugin(home, name) or {}).get('kind') == 'backend':
                        raise ValueError('Use the local backend controls')
                    body = _read_body(self)
                    config = body.get("config")
                    if not isinstance(config, dict):
                        raise ValueError("config must be an object")
                    result = plugin_registry.set_plugin_config(home, name, config)
                elif method == "POST" and re.fullmatch(r"/api/channels/[^/]+/accounts", path):
                    plugin_id = _identifier(urllib.parse.unquote(path.split("/")[3]))
                    body = _read_body(self)
                    account = body.get("account")
                    if account is None:
                        account = None
                    elif isinstance(account, str):
                        account = account.strip() or None
                    else:
                        raise ValueError("account must be a string")
                    title = body.get("title")
                    if title is not None and not isinstance(title, str):
                        raise ValueError("title must be a string")
                    result = channel_accounts.add_channel_account(home, plugin_id, account, title)
                elif method == "DELETE" and re.fullmatch(r"/api/channels/[^/]+/accounts/[^/]+", path):
                    parts = path.split("/")
                    result = channel_accounts.delete_channel_account(
                        home,
                        _identifier(urllib.parse.unquote(parts[3])),
                        _identifier(urllib.parse.unquote(parts[5])),
                    )
                elif method == "PUT" and re.fullmatch(r"/api/channels/[^/]+/accounts/[^/]+/credential", path):
                    parts = path.split("/")
                    body = _read_body(self)
                    result = channel_accounts.set_channel_credential(
                        home,
                        _identifier(urllib.parse.unquote(parts[3])),
                        _identifier(urllib.parse.unquote(parts[5])),
                        body,
                    )
                elif method == "POST" and re.fullmatch(r"/api/channels/[^/]+/accounts/[^/]+/verify", path):
                    parts = path.split("/")
                    result = channel_accounts.verify_and_bind_channel_account(
                        home,
                        _identifier(urllib.parse.unquote(parts[3])),
                        _identifier(urllib.parse.unquote(parts[5])),
                        router,
                    )
                elif method == "POST" and re.fullmatch(r"/api/channels/[^/]+/accounts/[^/]+/profile", path):
                    parts = path.split("/")
                    result = channel_accounts.refresh_channel_account(
                        home,
                        _identifier(urllib.parse.unquote(parts[3])),
                        _identifier(urllib.parse.unquote(parts[5])),
                    )
                elif method == "POST" and re.fullmatch(r"/api/channels/[^/]+/accounts/[^/]+/login", path):
                    parts = path.split("/")
                    result = channel_accounts.start_channel_login(
                        home,
                        _identifier(urllib.parse.unquote(parts[3])),
                        _identifier(urllib.parse.unquote(parts[5])),
                    )
                elif method == "GET" and re.fullmatch(r"/api/channel-logins/[^/]+", path):
                    session_id = urllib.parse.unquote(path.split("/")[3])
                    if not re.fullmatch(r"[A-Za-z0-9_-]+", session_id):
                        raise ValueError("Invalid channel login session")
                    result = channel_accounts.poll_channel_login(home, session_id)
                elif method == "GET" and path == "/api/snapshot":
                    query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
                    view = read_view(home)
                    result = {
                        "generatedAt": view["generatedAt"],
                        "snapshot": trace_snapshot_payload(view, trace_window(query, view["generatedAt"])),
                    }
                elif method == "GET" and path == "/api/steps":
                    query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
                    view = read_view(home)
                    result = trace_steps_payload(view, trace_window(query, view["generatedAt"]))
                elif method == "GET" and path == "/api/step-context":
                    query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
                    line_id = (query.get("lineId") or [""])[0]
                    step_id = (query.get("stepId") or [""])[0]
                    result = viewertrace.step_context(home, line_id, step_id)
                else:
                    self._send_bytes(404, b"", "text/plain; charset=utf-8")
                    return
                self._send_json(200, result)
            except Exception as exc:  # noqa: BLE001
                self._send_json(400, {"error": str(exc)})

        def do_GET(self) -> None:  # noqa: N802
            self._handle("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._handle("POST")

        def do_PUT(self) -> None:  # noqa: N802
            self._handle("PUT")

        def do_DELETE(self) -> None:  # noqa: N802
            self._handle("DELETE")

    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, name="multi-freehand-viewer", daemon=True)
    thread.start()
    return server
