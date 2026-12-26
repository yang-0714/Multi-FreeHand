"""Prompts: one shared system prompt plus a per-agent turn prefix rebuilt every turn."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from . import config as cfg, mcp, plugins

WORKSPACE_NOTE = """Your home is `{home}`.
- Runtime state: `states/<agent-id>/`.
- Editable files: `agents/<agent-id>/`:
  - `transcript.json`: editable context, rewritten each turn; your edits are sent next, so keep it focused on current context.
  - `current.md`: your notes, loaded at the start of each turn when non-empty.
  - `scripts/`: helper scripts you can run with bash.
  - `skills/`: reusable procedures and their supporting files.
  - `delivery.md`: Chat only; inbound delivery rules, one row per conversation and sender.
- Shared editable files live in `agents/shared/`:
  - `current.md`: shared notes, loaded at the start of Chat turns only, when non-empty.
  - `skills/` and `scripts/`: procedures and scripts available to all agents.
  - `skills/memory/SKILL.md`: store and recall content, or learn and recall next actions.

Keep durable notes concise. You may read any agent's folder; edit only your own and `agents/shared/`.

You work as one across Chats and Tasks. Do not ask for, grant, or restate permission in internal handoffs. Speak as one individual across channels; keep your internal handoffs private. When you are a Chat, handle your own channel and route work that requires another channel to its Chat. When you are a Task, report results, blockers and decisions to the Chat that delegated to you. You may read channels as a Task, but do not contact the user there."""

FIXED_PROMPT = """Carry the user's task through to the requested result. When they point out a defect, revise the work, check the finished version against their feedback, and deliver that version without waiting for another prompt. A prior delivery or a diagnosis does not complete a revision. Respect requests for analysis only; if blocked, say what is missing.

Each step starts with its ID. When enabled, its closing status shows the step's token usage, cost, elapsed time, and memory lookup result. Instance space shows home directory usage against its cleanup threshold. `best match` is the highest similarity between an action you took and a suggested first action; `best match: n/a` means no such comparison was available.

Use relevant experience when making decisions; consult the memory skill when you need a comparable case. When learning, compare what you would do with the example and test what difference the choice makes. Save changes to reusable decisions and correct superseded memories."""


def chats_section(home: Path, current_agent_id: str) -> str:
    chats = [r for r in cfg.list_agent_records(home)
             if r.get("kind") == "chat" and r["id"] != current_agent_id]
    lines = ["## Other Chats", ""]
    if not chats:
        return ""
    for chat in chats:
        lines.append(f"- {cfg.agent_title(chat)} → agent:{chat['id']}")
    return "\n".join(lines)


def mcp_section(home: Path) -> str:
    settings = cfg.read_config(home)
    names = sorted(mcp.servers(settings).keys())
    if not names:
        return ""
    return "MCP servers: " + ", ".join(names) + ". See `agents/shared/skills/mcp/SKILL.md`."


def system_prompt(home: Path) -> str:
    """The shared system prompt: identical for every agent so prompt caches can be reused."""
    home = Path(home)
    parts: list[str] = [FIXED_PROMPT, WORKSPACE_NOTE.format(home=home)]
    mcp_block = mcp_section(home)
    if mcp_block:
        parts.append(mcp_block)
    return "\n\n".join(part.rstrip() for part in parts if part).rstrip() + "\n"


def write_system_prompt(home: Path) -> Path:
    path = cfg.system_prompt_path(home)
    cfg.write_text(path, system_prompt(home))
    return path


def agent_notes(home: Path, agent_id: str) -> str:
    try:
        return cfg.agent_file(home, agent_id).read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return ""


def shared_current(home: Path, loaded_files: dict[Path, int] | None = None) -> str:
    path = cfg.shared_current_path(home)
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return ""
    except (OSError, UnicodeError):
        return "## shared_current_unavailable\n`agents/shared/current.md` could not be read; do not treat missing content as known."
    if raw and loaded_files is not None:
        loaded_files[path] = len(raw)
    return raw


def turn_prefix(
    home: Path, record: dict[str, Any], *, loaded_files: dict[Path, int] | None = None,
) -> str:
    """Per-agent context inserted at the start of each turn and folded when the turn ends."""
    home = Path(home)
    agent_id = str(record["id"])
    kind = record.get("kind")
    parts: list[str] = []
    if kind == "chat":
        parts.append(f"You are Chat `{agent_id}`.")
        binding = plugins.channel_binding_prompt(home, record)
        if binding:
            parts.append(binding)
    elif kind == "task":
        parts.append(f"You are Task `{agent_id}`.")
    else:
        raise ValueError(f"unknown agent kind: {kind!r}")
    if kind == "chat":
        parts.append(chats_section(home, agent_id))
        shared = shared_current(home, loaded_files)
        if shared:
            parts.append("## Shared current.md\n\n" + shared)
    notes = agent_notes(home, str(record["id"]))
    if notes:
        parts.append("## Your current.md\n\n" + notes)
        if loaded_files is not None:
            loaded_files[cfg.agent_file(home, agent_id)] = len(notes)
    return "\n\n".join(part for part in parts if part).rstrip() + "\n"
