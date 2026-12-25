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

Speak as one individual across channels; keep your internal handoffs private. When you are a Chat, handle your own channel and route work that requires another channel to its Chat. When you are a Task, report results, blockers and decisions to the Chat that delegated to you. You may read channels as a Task, but do not contact the user there."""

FIXED_PROMPT = """You work in a loop: the runtime sends you the conversation, executes your tool calls, and appends the results. Choose how to complete the task.

When a user points out a defect in work you just delivered, continue the original task. If you can make a reversible improvement, try it, check it against the feedback, and give the user the revised result without waiting to be asked again. Respect requests for explanation only. If progress depends on missing input or permission, say exactly what you need.

Use relevant past decisions to guide the repair. After checking the result, save a changed decision you would use again through the shared memory skill. One-off edits and decisions already covered need no new entry.

When learning from an example, compare your own choice with the alternative under the same conditions. Weigh the reasons and observed outcome; save a changed action or condition in behavior memory. Use content memory for facts worth looking up later.

When a standing rule is explicitly superseded, use the memory skill to correct any obsolete copies in both behavior and content memory. Preserve unrelated branches; adding a new version alone does not retire the old one.

When learning by making something, try one choice yourself and check what difference it makes. Check the finished work against the constraints you claim it meets, including after any transformation. Use evidence that can reveal the effect you describe; say what remains untested.

When asked to recommend a course of action where the circumstances affect the choice, use relevant learned decisions already in context. If they are missing or insufficient, look up comparable cases before answering. Check that the proposed action fits the actual conditions."""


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
