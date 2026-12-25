"""Recent outbound recipients for channel delivery decisions."""
from pathlib import Path
from typing import Any

from _shared import common as c, delivery, platform_compat as fcntl

RECENT_SEND_MS = 24 * 60 * 60 * 1000


def path_for(channel: str, account: str) -> Path | None:
    folder = delivery.chat_folder(channel, account, state=True)
    return None if folder is None else folder / "recent-sends.json"


def _read(path: Path) -> dict[str, int]:
    value = c.read_json(path, {})
    sent = value.get("sent") if isinstance(value, dict) else None
    if not isinstance(sent, dict):
        return {}
    return {
        key: at
        for key, at in sent.items()
        if isinstance(key, str) and isinstance(at, int) and not isinstance(at, bool)
    }


def sent_within(channel: str, account: str, sender: Any, window_ms: int) -> bool:
    if not isinstance(sender, str) or not sender:
        return False
    path = path_for(channel, account)
    if path is None:
        return False
    at = _read(path).get(sender)
    if at is None:
        return False
    elapsed = c.now_ms() - at
    return 0 <= elapsed <= window_ms


def record(path: Path | None, account: str, peer: str, state: dict[str, Any]) -> None:
    if path is None:
        return
    conversations = state.get("conversations") if isinstance(state, dict) else None
    conversation = conversations.get(f"{account}:{peer}") if isinstance(conversations, dict) else None
    sender = conversation.get("sender") if isinstance(conversation, dict) else None
    if not isinstance(sender, str) or not sender:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(".recent-sends.lock")
    now = c.now_ms()
    with lock_path.open("a+") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            sent = {
                key: at
                for key, at in _read(path).items()
                if 0 <= now - at <= RECENT_SEND_MS
            }
            sent[sender] = now
            c.write_json(path, {"sent": sent})
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
