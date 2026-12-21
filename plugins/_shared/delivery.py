"""Agent-edited sender rules for inbound channel messages."""
from __future__ import annotations

from _shared import platform_compat as fcntl
import json
from pathlib import Path
from typing import Any, Callable

from _shared import common as c


_bound_ids: dict[tuple[Path, str, str], str] = {}
MESSAGE_TTL_MS = 24 * 60 * 60 * 1000


def channel_dir(channel: str, account: str, *, state: bool = False) -> Path | None:
    """Return the bound Chat's channel-owned folder, creating no files."""
    from multi_freehand.runtime import config as cfg

    home = c.home()
    key = home, channel, account
    agent_id = _bound_ids.get(key)
    chat = cfg.read_agent_record(home, agent_id) if agent_id else None
    if not chat or (chat.get("channel"), chat.get("account")) != (channel, account):
        chat = cfg.find_chat(home, channel, account)
        if not chat:
            return None
        _bound_ids[key] = chat["id"]
    root = cfg.state_dir if state else cfg.agent_dir
    return root(home, chat["id"]) / channel


def sender_rule(channel: str, account: str, peer: str, sender: str | None) -> str | None:
    if not sender:
        return None
    folder = channel_dir(channel, account)
    if folder is None:
        return None
    path = folder / "delivery.json"
    try:
        rules = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if not isinstance(rules, dict) or not isinstance(rules.get(peer, {}), dict):
        raise ValueError(f"{path}: expected a map of conversation IDs to sender rules")
    entries = rules.get(peer, {})
    if sender not in entries:
        return None
    return c.one_of(entries[sender], ["steer", "remind", "queue", "none"], str(path))


def archive(channel: str, account: str, meta: dict, raw: Any, mode: str) -> Path | None:
    """Append one raw inbound message, discarding records older than MESSAGE_TTL_MS."""
    folder = channel_dir(channel, account, state=True)
    if folder is None:
        return None
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "messages.jsonl"
    now = c.now_ms()
    record = {
        "at": now,
        "account": account,
        "id": meta.get("id"),
        "peer": meta.get("target"),
        "sender": meta.get("sender"),
        "scope": meta.get("scope"),
        "delivery": mode,
        "raw": raw,
    }
    line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
    with (folder / ".messages.lock").open("a+") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            try:
                existing = path.read_text(encoding="utf-8").splitlines()
            except FileNotFoundError:
                existing = []
            cutoff = now - MESSAGE_TTL_MS
            kept: list[str] = []
            pruned = False
            for item in existing:
                try:
                    parsed = json.loads(item)
                except ValueError:
                    pruned = True
                    continue
                at = parsed.get("at") if isinstance(parsed, dict) else None
                if isinstance(at, int) and not isinstance(at, bool) and at >= cutoff:
                    kept.append(item)
                else:
                    pruned = True
            if pruned:
                tmp = folder / ".messages.jsonl.tmp"
                with tmp.open("w", encoding="utf-8") as out:
                    for item in kept:
                        out.write(item + "\n")
                    out.write(line)
                tmp.replace(path)
            else:
                with path.open("a", encoding="utf-8") as out:
                    out.write(line)
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    return path


def receive(channel: str, account: str, meta: dict, raw: dict, state: dict,
            default: Callable[[], str]) -> Any:
    mode = sender_rule(channel, account, meta["target"], meta["sender"]) or default()
    archived = archive(channel, account, meta, raw, mode)
    if mode == "none":
        return None
    result = c.receive_raw_event(channel, account, meta["id"], meta["target"], raw, state,
                                 sender=meta["sender"], scope=meta["scope"], delivery=mode)
    if archived is None:
        archive(channel, account, meta, raw, mode)
    return result


def help_text(channel: str, ids: str, example: str) -> str:
    return f"""

Inbound message delivery:
  Edit {channel}/delivery.json inside the bound Chat's agent folder (beside AGENT.md). Keys: {ids}.
  Example: {example}
  The sender rule takes priority even over an explicit @ of this bot: steer (inject at the next step),
  remind (queue with a pending-message reminder), queue (queue quietly), none (drop without waking).
  Without a sender rule, messages and reactions use the same defaults:
  explicit @ of this bot -> steer; sender messaged by this bot within 1 hour -> remind;
  direct message -> queue; group message from a sender messaged by this bot within 24 hours -> queue;
  other group messages -> none.
  Recipients messaged by this bot are recorded locally at states/<chat-id>/{channel}/recent-sends.json.
  Changes apply to the next message; remove an entry to restore defaults. An empty list is {{}}.

Inbound message archive:
  Every raw inbound message (including delivery=none) is appended as one JSON line to
  states/<chat-id>/{channel}/messages.jsonl inside the bound Chat's state folder. Each line has
  at, account, id, peer, sender, scope, delivery and raw. Records older than 24 hours are discarded
  when the archive is next written."""
