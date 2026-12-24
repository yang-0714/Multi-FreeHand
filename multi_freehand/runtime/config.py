"""Layout, agent records, and small file helpers for Multi-FreeHand."""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import sys
import threading
import time
from pathlib import Path
from typing import Any
from . import platform_compat

ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
TASK_ARCHIVE_GRACE_HOURS_DEFAULT = 24.0


def task_archive_grace_hours(settings: dict[str, Any] | None = None) -> float:
    data = settings if isinstance(settings, dict) else {}
    raw = data.get("task_archive_grace_hours", TASK_ARCHIVE_GRACE_HOURS_DEFAULT)
    if isinstance(raw, bool):
        return TASK_ARCHIVE_GRACE_HOURS_DEFAULT
    try:
        hours = float(raw)
    except (TypeError, ValueError):
        return TASK_ARCHIVE_GRACE_HOURS_DEFAULT
    if not math.isfinite(hours) or hours < 0:
        return TASK_ARCHIVE_GRACE_HOURS_DEFAULT
    return hours
MODEL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/@+\-]{0,199}$")
REASONING_EFFORTS = ("low", "medium", "high")
_locks: dict[str, threading.RLock] = {}
_locks_guard = threading.Lock()


def now() -> float:
    return time.time()


def default_home() -> Path:
    return Path(os.environ.get("MULTI_FREEHAND_HOME") or (Path.cwd() / ".multi-freehand")).expanduser().resolve()


def lock_for(path: Path | str) -> threading.RLock:
    key = str(Path(path).resolve())
    with _locks_guard:
        lock = _locks.get(key)
        if lock is None:
            lock = threading.RLock()
            _locks[key] = lock
        return lock


def read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def write_json(path: Path, data: Any) -> None:
    write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def write_text(path: Path, text: str) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with lock_for(p):
        tmp = p.with_suffix(p.suffix + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, p)


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    try:
        stream = path.open(encoding="utf-8")
    except FileNotFoundError:
        return []
    records = []
    with stream:
        for line in stream:
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(record, dict):
                records.append(record)
    return records


def append_jsonl(path: Path, record: dict[str, Any]) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with lock_for(p):
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")


def shared_dir(home: Path) -> Path:
    return Path(home) / "agents" / "shared"


def shared_current_path(home: Path) -> Path:
    return shared_dir(home) / "current.md"


def shared_memory_dir(home: Path) -> Path:
    return shared_dir(home) / "memory"


def shared_behavior_dir(home: Path) -> Path:
    return shared_dir(home) / "behavior"


def shared_skill_dir(home: Path) -> Path:
    return shared_dir(home) / "skills"


def shared_script_dir(home: Path) -> Path:
    return shared_dir(home) / "scripts"


def agent_dir(home: Path, agent_id: str) -> Path:
    return home / "agents" / agent_id


def state_dir(home: Path, agent_id: str) -> Path:
    return home / "states" / agent_id


def transcript_path(home: Path, agent_id: str) -> Path:
    return agent_dir(home, agent_id) / "transcript.json"


def record_path(home: Path, agent_id: str) -> Path:
    return state_dir(home, agent_id) / "record.json"


def events_path(home: Path, agent_id: str) -> Path:
    return state_dir(home, agent_id) / "events.jsonl"


def running_path(home: Path, agent_id: str) -> Path:
    return state_dir(home, agent_id) / "running"


def session_dir(home: Path, agent_id: str) -> Path:
    return state_dir(home, agent_id) / "session"


def skill_dir(home: Path, agent_id: str) -> Path:
    return agent_dir(home, agent_id) / "skills"


def script_dir(home: Path, agent_id: str) -> Path:
    return agent_dir(home, agent_id) / "scripts"


def agent_file(home: Path, agent_id: str) -> Path:
    return agent_dir(home, agent_id) / "current.md"


def migrate_agent_file(home: Path, agent_id: str) -> None:
    legacy = agent_dir(home, agent_id) / "AGENT.md"
    path = agent_file(home, agent_id)
    if legacy.is_file() and not path.exists():
        legacy.rename(path)


def chat_delivery_path(home: Path, agent_id: str) -> Path:
    return agent_dir(home, agent_id) / "delivery.md"


def recent_sends_path(home: Path, agent_id: str) -> Path:
    return state_dir(home, agent_id) / "recent-sends.json"


CHAT_DELIVERY_TEMPLATE = """# Delivery rules

Inbound delivery overrides for this Chat. Add one row per conversation and sender.
Modes: `steer`, `remind`, `queue`, `none`. Remove a row to restore defaults.

| peer | sender | mode |
| --- | --- | --- |
"""


def ensure_chat_files(home: Path, agent_id: str) -> None:
    delivery = chat_delivery_path(home, agent_id)
    if not delivery.exists():
        write_text(delivery, CHAT_DELIVERY_TEMPLATE)
    recent = recent_sends_path(home, agent_id)
    if not recent.exists():
        write_json(recent, {"sent": {}})


def ensure_agent_file(home: Path, agent_id: str) -> Path:
    migrate_agent_file(home, agent_id)
    path = agent_file(home, agent_id)
    if not path.exists():
        write_text(path, "")
    return path


def config_path(home: Path) -> Path:
    return home / "config.json"


def system_prompt_path(home: Path) -> Path:
    return home / "system_prompt.md"


def read_config(home: Path) -> dict[str, Any]:
    data = read_json(config_path(home), {})
    return data if isinstance(data, dict) else {}


def write_config(home: Path, data: dict[str, Any]) -> None:
    write_json(config_path(home), data)


def migrate_model_routing(home: Path) -> None:
    """Move the removed top-level `model` fallback into missing role defaults."""
    data = read_config(home)
    if "model" not in data:
        return
    updated = dict(data)
    legacy = _model_name(data.get("model"))
    if legacy:
        routing = updated.get("model_routing")
        routing = dict(routing) if isinstance(routing, dict) else {"version": 1}
        if type(routing.get("version")) is not int:
            routing["version"] = 1
        roles = routing.get("roles")
        roles = dict(roles) if isinstance(roles, dict) else {}
        for key in ("chat", "task"):
            if not _model_name(roles.get(key)):
                roles[key] = legacy
        routing["roles"] = roles
        updated["model_routing"] = routing
    updated.pop("model", None)
    write_config(home, updated)


def validate_agent_id(agent_id: str) -> str:
    if not isinstance(agent_id, str) or not ID_RE.fullmatch(agent_id):
        raise ValueError("agent id must be letters, digits, `_`, `.` and `-` (up to 64 characters)")
    return agent_id


def write_bin_shim(home: Path) -> Path:
    shim = home / "bin" / "multi-freehand"
    repo_root = Path(__file__).resolve().parents[2]
    return platform_compat.write_launcher(
        shim, [sys.executable, "-m", "multi_freehand"], pythonpath=repo_root,
    )


def plugin_state_dir(home: Path, plugin_id: str) -> Path:
    validate_agent_id(plugin_id)
    return Path(home) / "states" / "plugins" / plugin_id


def ensure_layout(home: Path) -> None:
    home = Path(home)
    home.mkdir(parents=True, exist_ok=True)
    for name in ("agents", "states", "runtime", "bin"):
        (home / name).mkdir(parents=True, exist_ok=True)
    shared_memory_dir(home).mkdir(parents=True, exist_ok=True)
    shared_behavior_dir(home).mkdir(parents=True, exist_ok=True)
    shared_skill_dir(home).mkdir(parents=True, exist_ok=True)
    shared_script_dir(home).mkdir(parents=True, exist_ok=True)
    current = shared_current_path(home)
    if not current.exists():
        template = Path(__file__).with_name("current_template.md")
        write_text(current, template.read_text(encoding="utf-8"))
    behavior_script = shared_behavior_dir(home) / "behavior_features.py"
    if not behavior_script.exists():
        template = Path(__file__).with_name("behavior_template.py")
        write_text(behavior_script, template.read_text(encoding="utf-8"))
    write_bin_shim(home)


def read_agent_record(home: Path, agent_id: str) -> dict[str, Any] | None:
    data = read_json(record_path(home, agent_id), None)
    return data if isinstance(data, dict) and data.get("id") else None


def write_agent_record(home: Path, record: dict[str, Any]) -> None:
    validate_agent_id(str(record.get("id") or ""))
    write_json(record_path(home, record["id"]), record)


def list_agent_records(home: Path) -> list[dict[str, Any]]:
    agents = Path(home) / "states"
    records: list[dict[str, Any]] = []
    if agents.exists():
        for d in sorted(agents.iterdir()):
            if not d.is_dir():
                continue
            record = read_json(d / "record.json", None)
            if isinstance(record, dict) and record.get("id"):
                records.append(record)
    return sorted(records, key=lambda r: (r.get("created_at") or 0, str(r.get("id")))) 


def agent_title(record: dict[str, Any]) -> str:
    return str(record.get("title") or record.get("id") or "")


def find_chat(home: Path, channel: str, account: str) -> dict[str, Any] | None:
    for record in list_agent_records(home):
        if record.get("kind") == "chat" and record.get("channel") == channel and record.get("account") == account:
            return record
    return None


def new_chat_id(home: Path, channel: str, account: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "-", account).strip("-") or "account"
    base = f"chat-{channel}-{safe}"[:58]
    candidate = base
    n = 2
    while read_agent_record(home, candidate) is not None:
        candidate = f"{base[:54]}-{n}"
        n += 1
    return candidate


def _task_number(agent_id: Any) -> int | None:
    if not isinstance(agent_id, str):
        return None
    match = re.fullmatch(r"task-(\d+)", agent_id)
    return int(match.group(1)) if match else None


def _record_task_max(home: Path) -> int:
    highest = 0
    states = Path(home) / "states"
    if not states.is_dir():
        return highest
    for path in (*states.glob("*/record.json"), *states.glob("*/merged/*/record.json")):
        record = read_json(path, None)
        if isinstance(record, dict):
            number = _task_number(record.get("id"))
            if number is not None:
                highest = max(highest, number)
    return highest


def _event_task_max(home: Path) -> int:
    highest = 0
    states = Path(home) / "states"
    if not states.is_dir():
        return highest
    for path in states.glob("*/events.jsonl"):
        try:
            stream = path.open(encoding="utf-8")
        except OSError:
            continue
        with stream:
            for line in stream:
                if '"turn_start"' not in line or '"source"' not in line:
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(event, dict) or event.get("kind") != "turn_start":
                    continue
                for item in event.get("inputs") or []:
                    if not isinstance(item, dict):
                        continue
                    source = item.get("source")
                    if isinstance(source, str) and source.startswith("agent:"):
                        number = _task_number(source[len("agent:"):])
                        if number is not None:
                            highest = max(highest, number)
    return highest


def next_task_id(home: Path) -> str:
    home = Path(home)
    sequence_path = home / "runtime" / "task-sequence"
    try:
        current = int(sequence_path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        current = 0
    highest = max(current, _record_task_max(home))
    if current <= 0:
        highest = max(highest, _event_task_max(home))
    n = highest + 1
    while read_agent_record(home, f"task-{n}") is not None:
        n += 1
    write_text(sequence_path, f"{n}\n")
    return f"task-{n}"


def delete_agent(home: Path, agent_id: str) -> dict[str, Any]:
    validate_agent_id(agent_id)
    record = read_agent_record(home, agent_id)
    if record is None:
        raise ValueError(f"unknown agent: {agent_id}")
    kind = record.get("kind")
    if kind not in ("chat", "task"):
        raise ValueError(f"only Chat and Task agents can be deleted: {agent_id}")

    address = f"agent:{agent_id}"
    config = read_config(home)
    updated = dict(config)
    changed = False
    routing = updated.get("model_routing")
    if isinstance(routing, dict):
        agents_map = routing.get("agents")
        if isinstance(agents_map, dict) and agent_id in agents_map:
            routing = dict(routing)
            agents_map = dict(agents_map)
            agents_map.pop(agent_id, None)
            routing["agents"] = agents_map
            updated["model_routing"] = routing
            changed = True
    per_agents = updated.get("agent_settings")
    if isinstance(per_agents, dict) and agent_id in per_agents:
        per_agents = dict(per_agents)
        per_agents.pop(agent_id, None)
        if per_agents:
            updated["agent_settings"] = per_agents
        else:
            updated.pop("agent_settings", None)
        changed = True
    budget = updated.get("budget")
    if isinstance(budget, dict) and budget.get("target") == address:
        budget = dict(budget)
        budget.pop("target", None)
        updated["budget"] = budget
        changed = True
    if changed:
        write_config(home, updated)

    budget_state_path = home / "runtime" / "budget.json"
    budget_state = read_json(budget_state_path, None)
    if isinstance(budget_state, dict):
        budget_state = dict(budget_state)
        state_changed = False
        last_wake = budget_state.get("lastWakeAt")
        if isinstance(last_wake, dict) and address in last_wake:
            last_wake = dict(last_wake)
            last_wake.pop(address, None)
            budget_state["lastWakeAt"] = last_wake
            state_changed = True
        if budget_state.get("lastTarget") == address:
            budget_state.pop("lastTarget", None)
            state_changed = True
        if state_changed:
            write_json(budget_state_path, budget_state)

    for path in (agent_dir(home, agent_id), state_dir(home, agent_id)):
        if path.exists():
            shutil.rmtree(path)
    return record


def _model_name(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    name = value.strip()
    return name if MODEL_NAME_RE.fullmatch(name) else ""


def _reasoning_effort(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    effort = value.strip()
    return effort if effort in REASONING_EFFORTS else ""


def agent_runtime_settings(
    home: Path,
    agent_id: str,
    record: dict[str, Any] | None = None,
) -> dict[str, Any]:
    data = read_config(home)
    if not isinstance(record, dict):
        record = read_agent_record(home, agent_id) or {}
    kind = record.get("kind")
    routing = data.get("model_routing") if isinstance(data.get("model_routing"), dict) else {}
    agents_map = routing.get("agents") if isinstance(routing.get("agents"), dict) else {}
    roles_map = routing.get("roles") if isinstance(routing.get("roles"), dict) else {}
    per_agents = data.get("agent_settings") if isinstance(data.get("agent_settings"), dict) else {}
    per = per_agents.get(agent_id) if isinstance(per_agents.get(agent_id), dict) else {}
    override_model = _model_name(agents_map.get(agent_id))
    role_model = _model_name(roles_map.get(kind))
    if override_model:
        model, source = override_model, "agent"
    elif role_model:
        model, source = role_model, "role"
    else:
        model, source = "", ""
    effort_override = _reasoning_effort(per.get("reasoning_effort"))
    global_effort = _reasoning_effort(data.get("reasoning_effort"))
    return {
        "model": model,
        "modelOverride": override_model,
        "modelSource": source if model else "",
        "roleModel": role_model,
        "reasoningEffort": effort_override or global_effort,
        "reasoningEffortOverride": effort_override,
        "globalReasoningEffort": global_effort,
    }


def ensure_session_config(home: Path, session_root: Path, agent_id: str | None = None) -> None:
    home_cfg = config_path(home)
    target = session_root / "config.json"
    existing = read_json(target, {})
    existing = dict(existing) if isinstance(existing, dict) else {}
    loaded = read_json(home_cfg, None) if home_cfg.exists() else None
    if isinstance(loaded, dict):
        data = dict(loaded)
        data.pop("model", None)
    else:
        # Missing or temporarily unreadable home config: keep the session's last valid settings.
        data = existing
        data.setdefault("status_line", True)
    data["workdir"] = str(home)
    if agent_id:
        settings = agent_runtime_settings(home, agent_id)
        if settings["model"]:
            data["model"] = settings["model"]
        if settings["reasoningEffort"]:
            data["reasoning_effort"] = settings["reasoningEffort"]
    write_json(target, data)
