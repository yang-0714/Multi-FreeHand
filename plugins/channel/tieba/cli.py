#!/usr/bin/env python3
"""Tieba channel plugin CLI: forum/thread reads, replies, private messages, QR login, polling, and channel worker."""

from __future__ import annotations

import json
import re
import signal
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

REPO_PLUGINS = Path(__file__).resolve().parents[2]
for _path in (str(REPO_PLUGINS), str(Path(__file__).resolve().parent)):
    if _path not in sys.path:
        sys.path.insert(0, _path)
from _shared import common as c  # noqa: E402
from _shared import platform_compat as fcntl
from _shared import delivery  # noqa: E402
import tieba_client as tc  # noqa: E402
import tieba_im as tim  # noqa: E402

PLUGIN = "tieba"
PDIR = Path(__file__).resolve().parent
CLI_HELP = "`multi-freehand plugin tieba --help`"
SEED = c.channel_seed()
RECENT_SEND_MS = 24 * 60 * 60 * 1000
DIGITS_RE = re.compile(r"\d+")
OPS = {
    "whoami": "Check Tieba login state and return the signed-in uid, nickname, and display name.",
    "list": "List threads in a forum: args {kw, pn?}.",
    "thread": "Read a thread page from the mobile site: args {tid, pn?}.",
    "hot": "Read App protobuf hot replies: args {tid, rn?, pn?, sort?, pid?, withComments?}.",
    "subs": "Read sub-replies (楼中楼) of a floor: args {tid, pid, pn?}.",
    "mentions": "List recent @ mentions: args {pn?}.",
    "dms": "List recent private messages through the Tieba IM WebSocket endpoint: args {lastMsgId?, limit?}.",
    "send": "Reply to a thread/floor/@ mention or send a private message; text only; returns a send receipt.",
    "sign": "Sign in to a forum: args {kw}.",
    "follow": "Follow or unfollow a forum: args {kw, action? ('follow'|'unfollow'), fid?}.",
    "verify": "Verify the stored BDUSS and return uid and nickname.",
    "login-start": "Runtime: create a Baidu Passport QR login image and return {key, image}.",
    "login-poll": "Runtime: poll a QR login session and store the BDUSS when confirmed.",
    "receive": "Runtime: deliver one raw @ mention or private message event unchanged to the bound Chat.",
}


def client_for(account: str, config: dict[str, Any]) -> tc.TiebaClient:
    return tc.TiebaClient(PDIR, account, config)


@contextmanager
def _state_transaction() -> Iterator[dict[str, Any]]:
    with c.state_lock(PDIR):
        state = c.load_state(PDIR, SEED)
        if not isinstance(state, dict):
            state = c.channel_seed()
        yield state
        c.write_json(c.state_path(PDIR), state)


# ---- recent outbound recipients ---------------------------------------------------------------------------------- #
def _recent_sends_path(account: str) -> Path | None:
    folder = delivery.chat_folder(PLUGIN, account, state=True)
    return None if folder is None else folder / "recent-sends.json"


def _recent_sends_read(path: Path) -> dict[str, int]:
    value = c.read_json(path, {})
    sent = value.get("sent") if isinstance(value, dict) else None
    if not isinstance(sent, dict):
        return {}
    return {
        key: at
        for key, at in sent.items()
        if isinstance(key, str) and isinstance(at, int) and not isinstance(at, bool)
    }


def _record_outbound(account: str, peer: str, state: dict[str, Any]) -> None:
    path = _recent_sends_path(account)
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
                for key, at in _recent_sends_read(path).items()
                if 0 <= now - at <= RECENT_SEND_MS
            }
            sent[sender] = now
            c.write_json(path, {"sent": sent})
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


# ---- send -------------------------------------------------------------------------------------------------------- #
def _positive_digits(value: Any, label: str) -> str:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise ValueError(f"{label} must be a positive integer")
    text = str(value).strip()
    if not DIGITS_RE.fullmatch(text) or int(text) <= 0:
        raise ValueError(f"{label} must be a positive integer")
    return text


def _parse_send_target(target: str) -> tuple[str, list[str]]:
    parts = target.split(":")
    if parts[0] == "thread":
        if len(parts) != 2:
            raise ValueError("thread target must be thread:<tid>")
        return "thread", [_positive_digits(parts[1], "tid")]
    if parts[0] == "floor":
        if len(parts) not in (3, 4):
            raise ValueError("floor target must be floor:<tid>:<pid> or floor:<tid>:<pid>:<subPid>")
        values = [
            _positive_digits(parts[1], "tid"),
            _positive_digits(parts[2], "pid"),
        ]
        if len(parts) == 4:
            values.append(_positive_digits(parts[3], "subPid"))
        return "floor", values
    if parts[0] == "mention":
        if len(parts) != 3:
            raise ValueError("mention target must be mention:<tid>:<pid>")
        return "mention", [
            _positive_digits(parts[1], "tid"),
            _positive_digits(parts[2], "pid"),
        ]
    if parts[0] == "dm":
        if len(parts) != 2:
            raise ValueError("dm target must be dm:<uid>")
        return "dm", [_positive_digits(parts[1], "uid")]
    if len(parts) == 1 and DIGITS_RE.fullmatch(parts[0]) and int(parts[0]) > 0:
        return "dm", [parts[0]]
    raise ValueError(
        "target must be thread:<tid>, floor:<tid>:<pid>[:<subPid>], mention:<tid>:<pid>, "
        "or a uid / dm:<uid>"
    )


def _sub_author(
    client: tc.TiebaClient, tid: str, pid: str, sub_pid: str, value: dict[str, Any]
) -> dict[str, str]:
    uid = value.get("replyUid")
    name = value.get("replyName")
    portrait = value.get("replyPortrait")
    if (
        uid not in (None, "")
        and isinstance(name, str)
        and name.strip()
        and isinstance(portrait, str)
        and portrait.strip()
    ):
        return {"uid": str(uid), "name": name, "portrait": portrait}
    try:
        subs = client.get_sub_replies(tid, pid, pn=1)
    except c.HttpError as exc:
        raise c.HttpError(f"Tieba could not load sub-replies: {exc}", rejected=True) from None
    found = next((item for item in subs if str(item.get("id")) == sub_pid), None)
    if found is None:
        raise c.HttpError(
            f"Tieba sub-reply {sub_pid} was not found under floor {pid}", rejected=True
        )
    author = found.get("author") if isinstance(found.get("author"), dict) else {}
    return {
        "uid": str(author.get("id") or ""),
        "name": str(author.get("nameShow") or author.get("name") or ""),
        "portrait": str(author.get("portrait") or ""),
    }


def _send_callable(
    client: tc.TiebaClient,
    value: dict[str, Any],
    kind: str,
    parts: list[str],
    text: str,
) -> Callable[[], Any]:
    if kind == "dm":
        uid = parts[0]

        def send_dm() -> Any:
            with tim.TiebaImClient(client) as im:
                return im.send_message(uid, text)

        return send_dm

    if kind == "thread":
        tid = parts[0]

        def send_thread() -> Any:
            forum = client.thread_forum(tid, kw=value.get("kw"), fid=value.get("fid"))
            return client.reply_floor(
                tid=tid, kw=forum["kw"], fid=forum["fid"], content=text
            )

        return send_thread

    if kind == "floor":
        tid, pid = parts[0], parts[1]
        sub_pid = parts[2] if len(parts) > 2 else ""

        def send_floor() -> Any:
            forum = client.thread_forum(tid, kw=value.get("kw"), fid=value.get("fid"))
            if sub_pid:
                author = _sub_author(client, tid, pid, sub_pid, value)
                return client.reply_sub(
                    tid=tid,
                    kw=forum["kw"],
                    fid=forum["fid"],
                    quote_id=pid,
                    sub_post_id=sub_pid,
                    content=text,
                    reply_uid=author["uid"],
                    reply_name=author["name"],
                    reply_portrait=author["portrait"],
                )
            return client.reply_sub(
                tid=tid,
                kw=forum["kw"],
                fid=forum["fid"],
                quote_id=pid,
                sub_post_id="0",
                content=text,
            )

        return send_floor

    tid, pid = parts[0], parts[1]

    def send_mention() -> Any:
        try:
            rows = client.ats_raw(1)
        except c.HttpError as exc:
            raise c.HttpError(f"Tieba could not load @ mentions: {exc}", rejected=True) from None
        match = next((row for row in rows if str(row.get("post_id") or "") == pid), None)
        if match is None:
            raise c.HttpError(
                f"Tieba @ mention {pid} was not found in recent notifications; "
                "use thread:<tid> or floor:<tid>:<pid> with kw instead",
                rejected=True,
            )
        mention = tc.map_at(match)
        kw = mention["fname"] or (value.get("kw") if isinstance(value.get("kw"), str) else "")
        fid = str(mention["fid"]) if mention["fid"] > 0 else None
        if mention["tid"] and kw:
            client.cache_thread(mention["tid"], kw=kw, fid=fid)
        forum = client.thread_forum(tid, kw=kw or None, fid=fid or value.get("fid"))
        if not mention["isFloor"]:
            try:
                parent = client.find_floor_of_sub_post(tid, pid)
            except c.HttpError as exc:
                raise c.HttpError(
                    f"Tieba could not locate the mention floor: {exc}", rejected=True
                ) from None
            replyer = mention["replyer"]
            if parent and replyer.get("nameShow") and replyer.get("portrait"):
                return client.reply_sub(
                    tid=tid,
                    kw=forum["kw"],
                    fid=forum["fid"],
                    quote_id=parent,
                    sub_post_id=pid,
                    content=text,
                    reply_uid=str(replyer.get("id") or ""),
                    reply_name=str(replyer.get("nameShow") or ""),
                    reply_portrait=str(replyer.get("portrait") or ""),
                )
        return client.reply_floor(
            tid=tid, kw=forum["kw"], fid=forum["fid"], content=text
        )

    return send_mention


def _send(
    account: str,
    config: dict[str, Any],
    value: dict[str, Any],
    state: dict[str, Any],
    turn: str | None,
) -> dict[str, Any]:
    client = client_for(account, config)
    value = {**value, "target": c.channel_target(value)}
    target = c.need(str(value.get("target") or ""), "target")
    if value.get("image") is not None:
        raise ValueError("Tieba send supports text only")
    c.content_fields(value, ("text",))
    text = c.need(value.get("text"), "text")
    if len(text) > tc.MAX_REPLY_CHARS:
        raise ValueError(f"text must be at most {tc.MAX_REPLY_CHARS} characters")
    client.bduss()
    kind, parts = _parse_send_target(target)
    if kind == "floor" and len(parts) == 2 and value.get("subPid") not in (None, ""):
        parts = [*parts, _positive_digits(value.get("subPid"), "subPid")]
    send_call = _send_callable(client, value, kind, parts, text)
    receipt = c.send_receipt(PLUGIN, account, value, state, send_call, turn=turn)
    if c.receipt_status(receipt)[0] == "ok":
        peer = parts[0] if kind == "dm" else target
        _record_outbound(account, peer, state)
    return receipt


def send(
    account: str,
    config: dict[str, Any],
    peer: str | None,
    message: dict[str, Any],
    *,
    state: dict[str, Any] | None = None,
    turn: str | None = None,
) -> dict[str, Any]:
    value = dict(message) if isinstance(message, dict) else {}
    if peer and not value.get("target"):
        value["target"] = peer
    if state is None:
        with _state_transaction() as loaded:
            return _send(account, config, value, loaded, turn)
    return _send(account, config, value, state, turn)


def send_job(account: str, config: dict[str, Any], job: dict[str, Any]) -> dict[str, Any]:
    return send(account, config, job.get("peer"), job.get("message") or {})


# ---- inbound @ mention polling ----------------------------------------------------------------------------------- #
FOLLOWINGS_TTL_MS = 24 * 60 * 60 * 1000
FOLLOWINGS_RETRY_MS = 60 * 60 * 1000
FOLLOWINGS_MAX_PAGES = 5


def followings_path(account: str) -> Path | None:
    folder = delivery.chat_folder(PLUGIN, account, state=True)
    return None if folder is None else folder / "followings.json"


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _forum_entries(value: Any) -> list[dict[str, str]] | None:
    if not isinstance(value, list):
        return None
    forums: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for item in value:
        if not isinstance(item, dict):
            return None
        raw_id = item.get("id")
        fid_text = "" if isinstance(raw_id, bool) else str(raw_id or "").strip()
        if not fid_text.isdigit():
            fid_text = ""
        raw_name = item.get("name")
        name_text = raw_name.strip() if isinstance(raw_name, str) else ""
        if not fid_text and not name_text:
            return None
        key = (fid_text, name_text)
        if key in seen:
            continue
        seen.add(key)
        forums.append({"id": fid_text, "name": name_text})
    return forums


def _load_followings_cache(path: Path, account: str, uid: str) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if data.get("account") != account or str(data.get("uid") or "") != uid:
        return None
    forums = _forum_entries(data.get("forums"))
    fetched = data.get("fetchedAt", 0)
    attempted = data.get("attemptedAt", 0)
    if (
        forums is None
        or not _is_int(fetched)
        or fetched < 0
        or not _is_int(attempted)
        or attempted < 0
    ):
        return None
    return {
        "version": 1,
        "account": account,
        "uid": uid,
        "forums": forums,
        "fetchedAt": fetched,
        "attemptedAt": attempted,
    }


def _followings_fresh(cache: dict[str, Any], now: int) -> bool:
    fetched = cache.get("fetchedAt")
    return _is_int(fetched) and 0 < fetched <= now and now - fetched < FOLLOWINGS_TTL_MS


def _followings_refresh_throttled(cache: dict[str, Any] | None, now: int) -> bool:
    if cache is None:
        return False
    attempted = cache.get("attemptedAt")
    return _is_int(attempted) and 0 < attempted <= now and now - attempted < FOLLOWINGS_RETRY_MS


@contextmanager
def _followings_lock(path: Path) -> Iterator[bool]:
    lock_path = path.with_name(".followings.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+") as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _forum_sets(forums: list[dict[str, str]]) -> dict[str, set[str]]:
    return {
        "ids": {item["id"] for item in forums if item["id"]},
        "names": {item["name"] for item in forums if item["name"]},
    }


def _fetch_followings_page(client: tc.TiebaClient, page: int) -> tuple[list[dict[str, str]], bool]:
    return client.followed_forums_page(page)


def _fetch_followed_forums(client: tc.TiebaClient) -> list[dict[str, str]]:
    forums: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for page in range(1, FOLLOWINGS_MAX_PAGES + 1):
        items, has_more = _fetch_followings_page(client, page)
        for item in items:
            key = (item.get("id") or "", item.get("name") or "")
            if key != ("", "") and key not in seen:
                seen.add(key)
                forums.append({"id": key[0], "name": key[1]})
        if not has_more:
            break
    return forums


def _save_followings_cache(path: Path, value: dict[str, Any]) -> None:
    tc._write_private_json(path, value)


def _refresh_followings(
    path: Path,
    account: str,
    client: tc.TiebaClient,
    uid: str,
    cache: dict[str, Any] | None,
    now: int,
) -> dict[str, set[str]]:
    old_forums = list(cache["forums"]) if cache else []
    fetched_at = cache["fetchedAt"] if cache else 0
    try:
        forums = _fetch_followed_forums(client)
    except Exception as exc:  # noqa: BLE001
        _save_followings_cache(
            path,
            {
                "version": 1,
                "account": account,
                "uid": uid,
                "fetchedAt": fetched_at,
                "attemptedAt": now,
                "forums": old_forums,
            },
        )
        print(f"tieba followings refresh failed: {exc}", file=sys.stderr, flush=True)
        return _forum_sets(old_forums)
    _save_followings_cache(
        path,
        {
            "version": 1,
            "account": account,
            "uid": uid,
            "fetchedAt": now,
            "attemptedAt": now,
            "forums": forums,
        },
    )
    return _forum_sets(forums)


def _followed_forums(
    account: str, client: tc.TiebaClient, now: int | None = None
) -> dict[str, set[str]]:
    empty = {"ids": set(), "names": set()}
    path = followings_path(account)
    if path is None:
        return empty
    uid = str(client.credentials().get("uid") or "").strip()
    if not uid.isdigit():
        uid = ""
    current_time = c.now_ms() if now is None else now
    cache = _load_followings_cache(path, account, uid)
    current = _forum_sets(cache["forums"]) if cache else empty
    if cache is not None and _followings_fresh(cache, current_time):
        return current
    if _followings_refresh_throttled(cache, current_time):
        return current
    with _followings_lock(path) as acquired:
        if not acquired:
            return current
        cache = _load_followings_cache(path, account, uid)
        current = _forum_sets(cache["forums"]) if cache else empty
        if cache is not None and _followings_fresh(cache, current_time):
            return current
        if _followings_refresh_throttled(cache, current_time):
            return current
        return _refresh_followings(path, account, client, uid, cache, current_time)


def _default_delivery(parsed: dict[str, Any], followed: dict[str, set[str]]) -> str:
    fid = parsed.get("fid") or ""
    if fid and fid != "0" and fid in followed["ids"]:
        return "remind"
    name = parsed.get("fname") or ""
    if name and name in followed["names"]:
        return "remind"
    return "queue"


def _parse_event(raw: dict[str, Any]) -> dict[str, Any] | None:
    tid = str(raw.get("thread_id") or raw.get("tid") or "")
    pid = str(raw.get("post_id") or raw.get("pid") or raw.get("id") or "")
    if not tid.isdigit() or int(tid) <= 0 or not pid.isdigit() or int(pid) <= 0:
        return None
    replyer = raw.get("replyer") if isinstance(raw.get("replyer"), dict) else {}
    sender_value = replyer.get("id") if replyer.get("id") is not None else raw.get("sender")
    sender = "" if sender_value in (None, "") else str(sender_value)
    return {
        "tid": tid,
        "pid": pid,
        "peer": f"mention:{tid}:{pid}",
        "sender": sender,
        "time": tc.to_int((raw.get("time") or 0)),
        "fname": str(raw.get("fname") or raw.get("kw") or ""),
        "fid": str(tc.to_int(raw.get("fid") or 0)),
    }


def _is_dm_event(raw: dict[str, Any]) -> bool:
    if raw.get("scope") == "dm":
        return True
    if (
        raw.get("thread_id") is not None
        or raw.get("post_id") is not None
        or raw.get("replyer") is not None
    ):
        return False
    sender = raw.get("sender")
    return raw.get("text") is not None and (
        isinstance(sender, dict) or sender not in (None, "")
    )


def _parse_dm_event(raw: dict[str, Any]) -> dict[str, Any] | None:
    sender_value = raw.get("sender")
    sender_meta = sender_value if isinstance(sender_value, dict) else {}
    if isinstance(sender_value, dict):
        sender_id = str(sender_value.get("id") or raw.get("sender_uid") or "").strip()
    else:
        sender_id = str(sender_value or raw.get("sender_uid") or "").strip()
    event_id = raw.get("id") if raw.get("id") not in (None, "") else raw.get("msgId")
    text = raw.get("text")
    msg_type = tc.to_int(
        raw.get("type") if raw.get("type") is not None else raw.get("msgType"), 1
    )
    if (
        event_id in (None, "")
        or not sender_id.isdigit()
        or int(sender_id) <= 0
        or msg_type != tim.MSG_TYPE_TEXT
        or not isinstance(text, str)
        or not text.strip()
    ):
        return None
    return {
        "id": str(event_id),
        "peer": sender_id,
        "sender": sender_id,
        "raw": {
            "id": str(event_id),
            "type": msg_type,
            "text": text,
            "time": tc.to_int(raw.get("time"), 0),
            "sender": {
                "id": sender_id,
                "name": str(sender_meta.get("name") or ""),
                "portrait": str(sender_meta.get("portrait") or ""),
            },
        },
    }


def receive_raw(
    args: dict[str, Any], state: dict[str, Any], account: str, config: dict[str, Any]
) -> Any:
    raw = args.get("event") if isinstance(args.get("event"), dict) else args
    if _is_dm_event(raw):
        parsed_dm = _parse_dm_event(raw)
        if parsed_dm is None:
            raise ValueError("event is missing a valid private message id, text, or sender")
        meta = {
            "id": parsed_dm["id"],
            "target": parsed_dm["peer"],
            "sender": parsed_dm["sender"],
            "scope": "dm",
        }
        return delivery.receive(
            PLUGIN, account, meta, parsed_dm["raw"], state, lambda: "queue"
        )
    parsed = _parse_event(raw)
    if parsed is None:
        raise ValueError("event is missing a valid thread id or post id")
    client = client_for(account, config)
    if parsed["fname"]:
        client.cache_thread(
            parsed["tid"], kw=parsed["fname"], fid=parsed["fid"] if parsed["fid"] != "0" else None
        )
    followed = _followed_forums(account, client)
    meta = {
        "id": parsed["pid"],
        "target": parsed["peer"],
        "sender": parsed["sender"],
        "scope": "mention",
    }
    return delivery.receive(
        PLUGIN, account, meta, raw, state, lambda: _default_delivery(parsed, followed)
    )


def _poll_account(
    account: str, config: dict[str, Any], *, received: list[Any] | None = None
) -> dict[str, Any]:
    client = client_for(account, config)
    poll = config.get("poll") if isinstance(config.get("poll"), dict) else {}
    replay_unread = bool(poll.get("replayUnread"))
    cursor_key = f"{account}:atme"
    with _state_transaction() as state:
        cursors = state.setdefault("cursors", {})
        if not isinstance(cursors, dict):
            cursors = {}
            state["cursors"] = cursors
        cursor = cursors.get(cursor_key)
    baseline = not isinstance(cursor, dict) and not replay_unread

    raw_rows = client.ats_raw(1)
    valid: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for row in raw_rows:
        parsed = _parse_event(row)
        if parsed is None:
            continue
        valid.append((parsed, row))
    client.cache_threads(
        [
            (parsed["tid"], parsed["fname"], parsed["fid"] if parsed["fid"] != "0" else "")
            for parsed, _row in valid
            if parsed["fname"]
        ]
    )
    now = c.now_ms()
    if baseline:
        max_pid = max((int(parsed["pid"]) for parsed, _row in valid), default=0)
        max_time = max((int(parsed["time"]) for parsed, _row in valid), default=0)
        with _state_transaction() as state:
            cursors = state.setdefault("cursors", {})
            if not isinstance(cursors, dict):
                cursors = {}
                state["cursors"] = cursors
            cursors[cursor_key] = {
                "pid": max_pid,
                "time": max_time,
                "initializedAt": now,
            }
        return {"baseline": True, "count": 0, "received": []}

    cursor_dict = cursor if isinstance(cursor, dict) else {}
    cursor_pid = tc.to_int(cursor_dict.get("pid"), 0)
    cursor_time = tc.to_int(cursor_dict.get("time"), 0)
    candidates = [
        (parsed, row)
        for parsed, row in valid
        if int(parsed["pid"]) > cursor_pid or int(parsed["time"]) > cursor_time
    ]
    candidates.sort(key=lambda item: (int(item[0]["time"]), int(item[0]["pid"])))
    followed = _followed_forums(account, client) if candidates else {"ids": set(), "names": set()}
    results: list[Any] = []
    last_pid = cursor_pid
    last_time = cursor_time
    for parsed, row in candidates:
        default_mode = _default_delivery(parsed, followed)
        meta = {
            "id": parsed["pid"],
            "target": parsed["peer"],
            "sender": parsed["sender"],
            "scope": "mention",
        }
        with _state_transaction() as state:
            result = delivery.receive(
                PLUGIN, account, meta, row, state, lambda mode=default_mode: mode
            )
            cursors = state.setdefault("cursors", {})
            if not isinstance(cursors, dict):
                cursors = {}
                state["cursors"] = cursors
            last_pid = max(last_pid, int(parsed["pid"]))
            last_time = max(last_time, int(parsed["time"]))
            cursors[cursor_key] = {
                "pid": last_pid,
                "time": last_time,
                "updatedAt": c.now_ms(),
            }
        if result is not None:
            results.append(result)
            if received is not None:
                received.append(result)
    return {"baseline": False, "count": len(results), "received": results}


def _poll_dms(
    account: str, config: dict[str, Any], *, received: list[Any] | None = None
) -> dict[str, Any]:
    poll = config.get("poll") if isinstance(config.get("poll"), dict) else {}
    replay_unread = bool(poll.get("replayUnread"))
    cursor_key = f"{account}:dm"
    with _state_transaction() as state:
        cursors = state.setdefault("cursors", {})
        if not isinstance(cursors, dict):
            cursors = {}
            state["cursors"] = cursors
        cursor = cursors.get(cursor_key)
    baseline = not isinstance(cursor, dict) and not replay_unread
    cursor_msg_id = tc.to_int(cursor.get("msgId"), 0) if isinstance(cursor, dict) else 0
    client = client_for(account, config)
    with tim.TiebaImClient(client) as im:
        pull_after = max(1, cursor_msg_id)
        messages = im.pull_messages(pull_after)
        self_uid = im.self_uid
    if not self_uid:
        credential_uid = str(client.credentials().get("uid") or "").strip()
        self_uid = credential_uid if credential_uid.isdigit() else ""
    messages = [
        message
        for message in messages
        if tc.to_int(message.get("id"), 0) > cursor_msg_id
    ]
    messages.sort(key=lambda message: tc.to_int(message.get("id"), 0))
    if baseline:
        max_id = max(
            [cursor_msg_id] + [tc.to_int(message.get("id"), 0) for message in messages]
        )
        with _state_transaction() as state:
            cursors = state.setdefault("cursors", {})
            if not isinstance(cursors, dict):
                cursors = {}
                state["cursors"] = cursors
            cursors[cursor_key] = {"msgId": max_id, "initializedAt": c.now_ms()}
        return {"baseline": True, "count": 0, "received": []}

    results: list[Any] = []
    for message in messages:
        msg_id = tc.to_int(message.get("id"), 0)
        if msg_id <= 0 or msg_id <= cursor_msg_id:
            continue
        sender = message.get("sender") if isinstance(message.get("sender"), dict) else {}
        sender_id = str(sender.get("id") or "")
        text = message.get("text") if isinstance(message.get("text"), str) else ""
        msg_type = tc.to_int(message.get("type"), 0)
        deliverable = (
            msg_type == tim.MSG_TYPE_TEXT
            and sender_id.isdigit()
            and int(sender_id) > 0
            and sender_id != self_uid
            and bool(text.strip())
        )
        if not deliverable:
            with _state_transaction() as state:
                cursors = state.setdefault("cursors", {})
                if not isinstance(cursors, dict):
                    cursors = {}
                    state["cursors"] = cursors
                cursor_msg_id = msg_id
                cursors[cursor_key] = {"msgId": cursor_msg_id, "updatedAt": c.now_ms()}
            continue
        raw = {
            "id": str(msg_id),
            "type": msg_type,
            "text": text,
            "time": tc.to_int(message.get("time"), 0),
            "sender": {
                "id": sender_id,
                "name": str(sender.get("name") or ""),
                "portrait": str(sender.get("portrait") or ""),
            },
        }
        meta = {"id": str(msg_id), "target": sender_id, "sender": sender_id, "scope": "dm"}
        with _state_transaction() as state:
            result = delivery.receive(PLUGIN, account, meta, raw, state, lambda: "queue")
            cursors = state.setdefault("cursors", {})
            if not isinstance(cursors, dict):
                cursors = {}
                state["cursors"] = cursors
            cursor_msg_id = msg_id
            cursors[cursor_key] = {"msgId": cursor_msg_id, "updatedAt": c.now_ms()}
        if result is not None:
            results.append(result)
            if received is not None:
                received.append(result)
    return {"baseline": False, "count": len(results), "received": results}


def listen(account: str, config: dict[str, Any]) -> None:
    poll = config.get("poll") if isinstance(config.get("poll"), dict) else {}
    if poll.get("enabled") is False:
        return
    stop = threading.Event()

    def on_signal(signum: int, frame: Any) -> None:
        stop.set()

    try:
        signal.signal(signal.SIGTERM, on_signal)
        signal.signal(signal.SIGINT, on_signal)
    except ValueError:
        pass
    interval = max(0.001, float(poll.get("intervalMs", 60000)) / 1000.0)
    next_tick = time.monotonic()
    while not stop.is_set():
        delay = next_tick - time.monotonic()
        if delay > 0 and stop.wait(delay):
            break
        try:
            _poll_account(account, config)
        except Exception as exc:  # noqa: BLE001
            print(f"tieba poll error: {exc.__class__.__name__}: {exc}", file=sys.stderr, flush=True)
        try:
            _poll_dms(account, config)
        except Exception as exc:  # noqa: BLE001
            print(f"tieba dm poll error: {exc.__class__.__name__}: {exc}", file=sys.stderr, flush=True)
        next_tick = time.monotonic() + interval


# ---- account and verification ------------------------------------------------------------------------------------ #
def verify(account: str, config: dict[str, Any]) -> dict[str, Any]:
    client = client_for(account, config)
    me = client.whoami(force=True)
    if not me.get("loggedIn"):
        raise ValueError(me.get("error") or "Tieba BDUSS is required")
    uid = str(me["uid"])
    name = str(me.get("nameShow") or me.get("name") or "")
    client.store_identity(uid, name)
    return {"ok": True, "account": account, "uid": uid, "uname": name}


def account_profile(account: str, config: dict[str, Any]) -> dict[str, Any]:
    client = client_for(account, config)
    me = client.whoami(force=True)
    if not me.get("loggedIn"):
        raise ValueError(me.get("error") or "Tieba BDUSS is required")
    name = str(me.get("nameShow") or me.get("name") or "").strip() or f"uid:{me.get('uid')}"
    return c.account_profile("百度贴吧", name)


def _int_arg(value: Any, label: str, default: int, minimum: int) -> int:
    if value is None:
        return default
    if isinstance(value, bool):
        raise ValueError(f"{label} must be an integer")
    try:
        parsed = tc.to_int(value, default=None)  # type: ignore[arg-type]
    except Exception:  # noqa: BLE001
        parsed = None
    if parsed is None or parsed < minimum:
        raise ValueError(f"{label} must be an integer >= {minimum}")
    return parsed


def execute(op: str, args: dict[str, Any], state: dict[str, Any], ctx: c.Ctx) -> Any:
    account, config = c.account_of(PLUGIN, args, ctx)
    client = client_for(account, config)
    if op == "whoami":
        return {"account": account, **client.whoami(force=True)}
    if op == "verify":
        return verify(account, config)
    if op == "login-start":
        return client.qr_login_start()
    if op == "login-poll":
        return client.qr_login_poll(args.get("key"))
    if op == "list":
        pn = _int_arg(args.get("pn"), "pn", 0, 0)
        return client.list_bar(args.get("kw"), pn=pn)
    if op == "thread":
        pn = _int_arg(args.get("pn"), "pn", 1, 1)
        return client.read_thread(args.get("tid"), page=pn)
    if op == "hot":
        tid = _positive_digits(args.get("tid"), "tid")
        rn = _int_arg(args.get("rn"), "rn", 30, 1)
        if rn > 200:
            raise ValueError("rn must be at most 200")
        pn = _int_arg(args.get("pn"), "pn", 1, 1)
        sort = _int_arg(args.get("sort"), "sort", 1, 0)
        pid = _int_arg(args.get("pid"), "pid", 0, 0)
        posts = client.hot_replies(
            tid,
            rn=rn,
            pn=pn,
            with_comments=bool(args.get("withComments")),
            sort=sort,
            pid=pid,
        )
        return {"tid": tid, "count": len(posts), "posts": posts}
    if op == "subs":
        tid = _positive_digits(args.get("tid"), "tid")
        pid = _positive_digits(args.get("pid"), "pid")
        pn = _int_arg(args.get("pn"), "pn", 1, 1)
        subs = client.get_sub_replies(tid, pid, pn=pn)
        return {"tid": tid, "pid": pid, "count": len(subs), "subs": subs}
    if op == "mentions":
        pn = _int_arg(args.get("pn"), "pn", 1, 1)
        mentions = client.ats(pn)
        return {"account": account, "pn": pn, "count": len(mentions), "mentions": mentions}
    if op == "dms":
        last_msg_id = _int_arg(args.get("lastMsgId"), "lastMsgId", 1, 0)
        limit = _int_arg(args.get("limit"), "limit", 50, 1)
        if limit > 200:
            raise ValueError("limit must be at most 200")
        with tim.TiebaImClient(client) as im:
            messages = im.pull_messages(max(1, last_msg_id))
        if len(messages) > limit:
            messages = messages[-limit:]
        return {"account": account, "count": len(messages), "messages": messages}
    if op == "sign":
        return client.sign(args.get("kw"))
    if op == "follow":
        action = args.get("action") or "follow"
        return client.follow(args.get("kw"), action=action, fid=args.get("fid"))
    if op == "send":
        return send(account, config, None, args, state=state, turn=ctx.turn)
    if op == "receive":
        return receive_raw(args, state, account, config) or {"ignored": True}
    raise ValueError(f"Unknown tieba operation: {op}")


def system(state: dict[str, Any], data: dict[str, Any], _ctx: c.Ctx) -> str:
    return c.channel_system(CLI_HELP)


def main() -> int:
    if sys.argv[1:2] == ["worker"]:
        try:
            return c.worker_entry(
                PLUGIN,
                PDIR,
                listen,
                send_job,
                receive_enabled=lambda config: (config.get("poll") or {}).get("enabled") is not False,
            )
        except Exception as exc:  # noqa: BLE001
            print(f"error: {exc}", file=sys.stderr)
            return 1
    if sys.argv[1:2] == ["_account"]:
        return c.run_account_hook(PLUGIN, PDIR, account_profile)
    return c.run_domain(PLUGIN, PDIR, SEED, OPS, execute, system, extra_help=HELP_EXTRA)


HELP_EXTRA = """Operation details:
  Common:
    Arguments are one JSON object (pass "-" to read it from stdin). Output is JSON on stdout; errors go to stderr
    with exit 1. account? defaults to the current Chat's account on tieba, otherwise "default".
    Tieba requests are serialized and spaced by requestGapMs (default 1200 ms); tbs, forum fids, and thread
    forum lookups are cached under plugins/channel/tieba/state/cache/<account>.json. A Baidu security
    verification page ("百度安全验证") trips a persistent cooldown for breakerMinutes (default 30), stored in
    plugins/channel/tieba/state/cooldown.json; requests (including sends) are refused until it expires.

  send
    Reply as the signed-in Tieba account. Text is required and limited to 1-400 characters.
    args:
      target   string (required) - one of:
               thread:<tid>                 post a new floor in thread <tid>;
               floor:<tid>:<pid>            post a sub-reply (楼中楼) under floor <pid>;
               floor:<tid>:<pid>:<subPid>   reply to sub-reply <subPid> under floor <pid>;
               mention:<tid>:<pid>          reply to a recent @ notification (new floor when is_floor=1,
                                            otherwise a sub-reply under the parent floor when locatable);
               <uid>                        send a private message to user <uid>;
               dm:<uid>                     same as <uid> (explicit private-message target).
               A channel address "channel:tieba:<account>:<target>" is also accepted; its peer is used.
      text     string (required) - reply body, 1-400 characters.
      kw?      string - forum name hint, avoids an extra thread page lookup for thread/floor targets.
      fid?     string - forum fid hint, avoids an extra forum list lookup for thread/floor targets.
      subPid?  string - sub-reply id for floor targets (alternative to the fourth target segment).
      replyUid?, replyName?, replyPortrait? - author metadata for floor:<tid>:<pid>:<subPid>; when omitted,
               the plugin reads the floor's sub-replies to find that sub-reply author.
      idempotencyKey? string - replay protection handled by the send contract.
    returns receipt JSON:
      {"account", "target", "text", "turn", "at", "sent": true|false|"unknown", "messageId"?, "result"?,
       "error"?}. sent=false means definitely not posted (validation, cooldown, or platform rejection);
      sent="unknown" means the outcome is unconfirmed after a transport failure and is never retried
      automatically. The CLI still exits 0 for a receipt, so always inspect sent.
    example: multi-freehand plugin tieba send '{"target":"thread:123456","text":"hello"}'
    example: multi-freehand plugin tieba send '{"target":"floor:123456:789012","text":"hello"}'
    example: multi-freehand plugin tieba send '{"target":"mention:123456:789012","text":"hello"}'
    example: multi-freehand plugin tieba send '{"target":"2913164113","text":"hello"}'

  list
    List threads in a forum using /mo/q/m?kw=<kw>&pn=<pn>.
    args: kw (required), pn? (default 0).
    returns {"kw", "fid", "threads": [{"id", "title", "reply"}]}.

  thread
    Read one page of a thread using /mo/q/m?kz=<tid>&pn=<offset>; each page is 30 floors.
    args: tid (required), pn? (page number, default 1; converted to the floor offset).
    returns {"tid", "title", "kw", "fid", "floors", "floorNos", "floorIds", "page", "pages", "replyNum",
    "hotFloors", "images", "imageCount"}.

  hot
    Read App protobuf hot replies (/c/f/pb/page?cmd=302001), sorted by likes.
    args: tid (required), rn? (default 30, 1-200), pn? (default 1), sort? (default 1),
    pid? (optional floor id), withComments? (boolean, default false).
    returns {"tid", "count", "posts": [{"id", "floor", "authorId", "likes", "replies", "subIds", "text"}]}.

  subs
    Read sub-replies (楼中楼) of a floor (/c/f/pb/floor?cmd=302002).
    args: tid (required), pid (required floor id), pn? (default 1).
    returns {"tid", "pid", "count", "subs": [{"id", "text", "floor", "agree", "time", "author"}]}.

  mentions
    List recent @ mentions from /c/u/feed/atme.
    args: pn? (default 1). returns {"account", "pn", "count", "mentions": [...]}; each mention has fname, fid,
    tid, pid, quotePid, time, isFloor, type, content, title, and replyer {id, name, nameShow, portrait}.

  dms
    List recent private messages from the account's Tieba IM private group through the WebSocket endpoint
    (ws://im.tieba.baidu.com:8000 by default; config imURL; frames are encrypted with openssl).
    args: lastMsgId? (integer >= 0, default 1; messages with id greater than lastMsgId are returned),
    limit? (integer, default 50, range 1-200; keeps the latest N messages).
    returns {"account", "count", "messages": [{"id", "type", "text", "time",
    "sender": {"id", "name", "portrait"}}]}. type 1 is a text private message, type 22 is a read event,
    and type 30 is a system card. Includes the account's own messages.

  sign
    Sign in to a forum once per day (or return the platform message if already signed).
    args: kw (required). returns {"ok": true, "kw", "count"?} or {"ok": false, "kw", "msg"}.

  follow
    Follow or unfollow a forum through the App API.
    args: kw (required), action? ("follow" default, or "unfollow"), fid? (optional to skip lookup).
    returns {"ok": true, "kw", "fid"}.

  whoami
    Check the stored BDUSS live. args: {"account?": "..."}.
    returns {"account", "loggedIn": true, "uid", "name", "nameShow"} or {"account", "loggedIn": false, "error"?}.

  verify
    Verify the stored BDUSS with /dc/common/tbs and /mo/q/newmoindex?need_user=1; caches uid/nickname for the
    account hint. args: {"account?": "..."}. returns {"ok": true, "account", "uid", "uname"}.

  login-start / login-poll
    Runtime QR login through Baidu Passport (used by the Web channel dialog; manual BDUSS entry also works).
    login-start creates a QR PNG (5 minute TTL) and returns {"key", "image": "data:image/png;base64,..."}.
    login-poll takes {"account?", "key"} and returns {"status": "pending"|"scanned"|"expired"|"done", "uid"?}.
    Confirming on the phone exchanges the QR token for BDUSS and writes the credential file.

  receive
    Runtime operation: deliver one raw @ mention or private message event unchanged to the bound Chat.
    Mention events use thread_id/tid and post_id/pid; private message events are normalized maps with id, type,
    text, time, and sender {id, name, portrait}. Mention delivery follows delivery.md rules first, then
    defaults by whether the mention's forum is followed by this account; private messages use the same
    delivery.md rule and default to queue.
    args: account? string; event? object (or raw top-level fields).
    returns the runtime channel_receive response, {"ignored": true} for delivery=none, or {"duplicate": true}.

  Worker polling:
    The worker polls /c/u/feed/atme and the Tieba IM private-message endpoint every poll.intervalMs (both run
    each tick; an error in one does not block the other). The first poll of each feed establishes a cursor
    without replaying existing items unless poll.replayUnread is true. Each new mention is delivered with peer
    "mention:<tid>:<pid>", sender = replyer.id, scope="mention". Delivery follows the sender rule in
    delivery.md rules first; without a rule, mentions in a forum followed by this account default to remind
    and everyone else to queue.
    Private messages use cursor key <account>:dm storing the highest msgId seen. Only msgType=1 text messages
    from other users are delivered; the account's own messages, read events (type 22), and system cards
    (type 30) are skipped while the cursor still advances. Each private message is delivered with peer = sender
    uid, sender = sender uid, scope="dm", and raw {"id", "type", "text", "time",
    "sender": {"id", "name", "portrait"}}. Without a rule, private messages default to queue. Successful sends
    update recent-sends.json.

Configuration (plugins/channel/tieba/state/config.json):
  accounts.<account>: {title, baseURL, appURL, passportURL, imURL, requestGapMs, breakerMinutes,
    poll: {enabled (default true), intervalMs (default 60000), replayUnread (default false),
           requestTimeoutS (default 20, 1-22)}}.
  baseURL defaults to https://tieba.baidu.com, appURL to https://tiebac.baidu.com, passportURL to
  https://passport.baidu.com, imURL to ws://im.tieba.baidu.com:8000.
  Private messages use the same BDUSS over the Tieba IM WebSocket; frames are encrypted with AES-256-ECB using
  the `openssl` command dependency. Credentials live in plugins/channel/tieba/state/accounts/<account>.json
  (0600): {bduss, uid?, name?, saved_at}. BDUSS is never put in logs, prompts, or process arguments; curl reads
  it from a 0600 cookie jar (plugins/channel/tieba/state/accounts/<account>.jar). Scan the QR code or paste the
  BDUSS cookie value in the Web account dialog; verify with `verify`.

Message tool notes:
  Target channel:tieba:<account>:<peer> with a structured message map {"text": "..."}; text is required.
  Inbound @ mentions arrive with peer mention:<tid>:<pid> and private messages arrive with peer <uid>, so
  replying to the same channel peer replies to the mention or sends a private message to that user; to reply
  elsewhere use target thread:<tid>, floor:<tid>:<pid>, or dm:<uid> explicitly.
  A channel target has no expect map; timeout_s waits for any inbound reply from the same peer.

Inbound message delivery:
  Edit delivery.md (a Markdown table) in the bound Chat's agent folder (beside AGENT.md). Table columns:
  | peer | sender | mode |. Keys: peer "mention:<tid>:<pid>" -> replyer uid (the mention sender);
  <uid> -> sender uid for private messages.
  Example rows: | mention:123456:789012 | 10001 | remind |
                | 2913164113 | 2913164113 | steer |
  The sender rule takes priority: steer (inject at the next step), remind (queue with a pending-message
  reminder), queue (queue quietly), none (drop without waking).
  Without a rule: the mention's forum is followed by this account -> remind; everyone else -> queue.
  Private messages without a rule -> queue.
  The account followed-forum list (/c/f/forum/like) is mirrored locally at
  states/<chat-id>/followings.json inside the bound Chat's state folder and refreshed at most once per
  day (failed refreshes keep the previous copy and retry after one hour). Without a bound Chat, unconfigured
  mentions default to queue and the list is not refreshed.
  Recipients messaged by this bot are recorded locally at states/<chat-id>/recent-sends.json.
  Changes apply to the next message; remove a row to restore defaults. An empty table means no overrides.

Inbound message archive:
  Every raw inbound @ mention or private message (including delivery=none) is appended as one JSON line to
  states/<chat-id>/messages.jsonl inside the bound Chat's state folder. Each line has
  at, account, id, peer, sender, scope, delivery and raw. raw is the original @ notification JSON, or the
  normalized private-message map {id, type, text, time, sender {id, name, portrait}}. Records older than
  24 hours are discarded when the archive is next written.

Runtime-only operations: system, worker (not agent commands)."""


if __name__ == "__main__":
    raise SystemExit(main())
