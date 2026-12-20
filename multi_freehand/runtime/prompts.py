"""Prompts: one shared system prompt plus a per-agent turn prefix rebuilt every turn."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from . import config as cfg, mcp, messages, plugins

WORKSPACE_NOTE = """Your home is `{home}`.
- Runtime and plugin state: `states/<agent-id>/`. For a Chat, raw inbound messages (including `delivery=none`) are archived for 24 hours at `states/<agent-id>/<channel>/messages.jsonl`.
- Editable files: `agents/<agent-id>/`:
  - `transcript.json`: editable context, rewritten each turn; your edits are sent next, so keep it focused on current context.
  - `AGENT.md`: durable notes, reread each turn and appended to your turn prefix when non-empty; keep it concise, distill mature parts into skills, record lessons from blockers or user dissatisfaction, and never use it for logs or runtime state.
  - `skills/<skill-name>/SKILL.md`: reusable procedures, optional supporting files, name/description/author/contact front matter; read when useful, copy from shared `agents/*/skills/` when worth retaining."""

FIXED_PROMPT = """You run inside a minimal framework: one loop that sends this conversation to you, executes the tools you call, and appends their results. Nothing else is decided for you. How you approach the task, how you use your context, and so on are all yours to manage. We do not restrict how you complete the task; your goal is to complete it as efficiently and accurately as possible, giving it your best effort.

Your tools and their fields and usage are described in the tool definitions.

At the start of every turn a developer message is inserted with your role and role instructions. This turn prefix is rebuilt each turn and removed when the turn ends, so it is not part of your persistent transcript. Its content is dynamic and counts toward every turn's input: keep it concise to limit overhead and keep prompt caching effective. A turn ends when you reply without calling any tool; that reply is not automatically sent to any channel.

Do not send acknowledgement-only messages. Message another agent only when you have a concrete result, question, decision, or blocker.
"""

CHAT_ROLE = """You are Chat `{id}`. You interact with the user on this channel and are responsible for channel-related operations. When the interaction involves non-channel work, you may handle simple requests as long as real-time interaction is not affected.

Externally, all channels form one whole and share a single identity. When the user refers to "you", they mean you across all channels, not only the Chat on the current channel. Speak and act as one individual in all external interactions. Do not disclose how work is divided or handed off internally.

When the interaction involves a channel that another agent is responsible for, refine the request and forward it to that channel's agent.

When the interaction involves a complex task, break it down and plan it, then use the `fork` tool to create a Task agent from your context at a chosen step and send it the task facts with the message tool.

When a Task finishes, you may keep it around if you may need to follow up with it. Once a Task is no longer needed, review its AGENT.md and skills/, incorporate any useful lessons or skills into your own files, then call `merge` to archive its history and remove the Task."""

TASK_ROLE = """You are Task `{id}`.

You take ownership of the tasks you receive and keep the delegator updated promptly when you reach milestones. Keep reusable lessons in your AGENT.md and skills/ so your delegating Chat can retain them.

You can view channels, but do not send messages to the user through channels afterwards."""


def chats_section(home: Path) -> str:
    chats = [r for r in cfg.list_agent_records(home) if r.get("kind") == "chat"]
    lines = ["## Chats", ""]
    if not chats:
        lines.append("No Chats are configured.")
        return "\n".join(lines)
    for chat in chats:
        address = messages.channel_address(str(chat.get("channel", "")), str(chat.get("account", "")))
        positioning = cfg.agent_title(chat) if chat.get("title") else "(no positioning given)"
        lines.append(
            f"- agent:{chat['id']} — positioning: {positioning} — contact: agent:{chat['id']} (channel {address})"
        )
    return "\n".join(lines)


def mcp_section(home: Path) -> str:
    settings = cfg.read_config(home)
    names = sorted(mcp.servers(settings).keys())
    if not names:
        return ""
    return "## MCP servers\n\n" + mcp.note(names, "multi-freehand mcp")


def system_prompt(home: Path) -> str:
    """The shared system prompt: identical for every agent so prompt caches can be reused."""
    home = Path(home)
    parts: list[str] = [FIXED_PROMPT, WORKSPACE_NOTE.format(home=home)]
    plugins_prompt = plugins.plugins_prompt(home)
    if plugins_prompt:
        parts.append(plugins_prompt)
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


def turn_prefix_details(home: Path, record: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
    """Build the formal prefix once and return hash-only plugin contribution receipts."""
    home = Path(home)
    agent_id = str(record["id"])
    kind = record.get("kind")
    parts: list[str] = []
    if kind == "chat":
        parts.append(CHAT_ROLE.format(id=agent_id))
        binding = plugins.channel_binding_prompt(home, record)
        if binding:
            parts.append(binding)
    elif kind == "task":
        parts.append(TASK_ROLE.format(id=agent_id))
    else:
        raise ValueError(f"unknown agent kind: {kind!r}")
    if kind == "chat":
        parts.append(chats_section(home))
    contributions, receipts = plugins.turn_prefix_contribution_receipts(home, record, str(kind))
    parts.extend(contributions)
    notes = agent_notes(home, str(record["id"]))
    if notes:
        parts.append("## Your AGENT.md\n\n" + notes)
    return "\n\n".join(part for part in parts if part).rstrip() + "\n", receipts


def turn_prefix(home: Path, record: dict[str, Any]) -> str:
    """Per-agent context inserted at the start of each turn and folded when the turn ends."""
    return turn_prefix_details(home, record)[0]
