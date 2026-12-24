#!/usr/bin/env python3
"""QQ channel plugin runtime: gateway listener, API helpers, and channel worker."""

from __future__ import annotations

import json
import signal
import sys
import threading
import urllib.parse
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from _shared import common as c  # noqa: E402
from _shared import platform_compat as fcntl
from _shared import delivery
from _shared.ws import WebSocket  # noqa: E402

PLUGIN = "qq"
PDIR = Path(__file__).resolve().parent
STATE_LOCK = threading.Lock()
OPS = {
    "send": "发送 QQ 消息（文本或富媒体）；sent=true/false/unknown，unknown 不自动重试。",
    "receive": "运行期：接收原始 QQ 网关事件。",
    "listen": "运行期：连接 QQ 网关，独立前台进程接收入站消息。",
    "verify": "测试 QQ 机器人凭证是否可用，返回网关连接是否成功。",
    "bot": "读取机器人资料。",
    "user": "读取用户资料。",
    "group": "读取群资料。",
    "members": "读取群成员列表。",
    "member": "读取群成员资料。",
    "recall": "撤回机器人消息，平台有时间限制。",
    "upload": "上传媒体但不发送，返回 file_info。",
    "media": "发送已上传的媒体。",
}
RUNTIME_OPS = {key: value for key, value in OPS.items() if key in {"receive", "listen", "verify"}}
SEED = c.channel_seed()
ALLOWED_EVENTS = ["C2C_MESSAGE_CREATE", "GROUP_AT_MESSAGE_CREATE", "GROUP_MESSAGE_CREATE"]
RECENT_SEND_MS = 24 * 60 * 60 * 1000
REMIND_SEND_MS = 60 * 60 * 1000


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


def _sent_within(account: str, sender: Any, window_ms: int) -> bool:
    if not isinstance(sender, str) or not sender:
        return False
    path = _recent_sends_path(account)
    if path is None:
        return False
    at = _recent_sends_read(path).get(sender)
    if at is None:
        return False
    elapsed = c.now_ms() - at
    return 0 <= elapsed <= window_ms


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


def _default_delivery(account: str, meta: dict[str, Any]) -> str:
    if meta["delivery"] == "steer":
        return "steer"
    sender = meta.get("sender")
    if _sent_within(account, sender, REMIND_SEND_MS):
        return "remind"
    if meta["scope"] == "user":
        return "queue"
    if _sent_within(account, sender, RECENT_SEND_MS):
        return "queue"
    return "none"


def credentials(account: str) -> dict[str, Any]:
    return c.read_channel_credential(PDIR, account)


def token(account: str, config: dict[str, Any], credential: dict[str, Any] | None = None) -> str:
    values = credential if credential is not None else credentials(account)
    result = c.http_json(
        str(config.get("tokenURL") or "https://bots.qq.com/app/getAppAccessToken"),
        method="POST",
        body={
            "appId": c.need(values.get("appId"), "QQ App ID"),
            "clientSecret": c.need(values.get("appSecret"), "QQ App Secret"),
        },
    )
    return c.need(result.get("access_token") if isinstance(result, dict) else None, "QQ access_token")


def api(account: str, config: dict[str, Any], path: str, method: str = "GET", body: Any = None) -> Any:
    headers = {"authorization": f"QQBot {token(account, config)}"}
    if body is not None:
        headers["content-type"] = "application/json"
    return c.http_json(
        f"{config.get('baseURL') or 'https://api.sgroup.qq.com'}{path}",
        method=method,
        headers=headers,
        body=body,
    )


def event_meta(row: Any) -> dict[str, Any] | None:
    """Extract routing/dedupe metadata without modifying the raw gateway payload."""
    if not isinstance(row, dict):
        return None
    event = row.get("d") if isinstance(row.get("d"), dict) else row
    kind = row.get("t") or row.get("type")
    if kind and kind not in ALLOWED_EVENTS:
        return None
    author = event.get("author") if isinstance(event.get("author"), dict) else {}
    sender = (
        author.get("user_openid")
        or author.get("member_openid")
        or author.get("id")
        or event.get("sender")
        or row.get("sender")
    )
    target = event.get("group_openid") or sender or event.get("target") or row.get("target")
    event_id = event.get("id") or row.get("id")
    if not event_id or not target:
        return None
    scope = event.get("scope") or row.get("scope") or ("group" if event.get("group_openid") else "user")
    mode = "steer" if kind == "GROUP_AT_MESSAGE_CREATE" else "queue" if scope == "user" else "none"
    return {
        "id": str(event_id),
        "target": str(target),
        "sender": sender,
        "scope": scope,
        "delivery": mode,
    }


def message_content_text(row: Any) -> str:
    if not isinstance(row, dict):
        return ""
    event = row.get("d") if isinstance(row.get("d"), dict) else row
    for source in (event, row):
        content = source.get("content")
        if isinstance(content, str) and content.strip():
            return content.strip()
    return ""


def _segment(value: Any) -> str:
    return urllib.parse.quote(c.need(value, "id"), safe="")


def _target_path(args: dict[str, Any]) -> str:
    scope = args.get("scope") or "user"
    if scope not in ("user", "group"):
        raise ValueError("Invalid scope")
    return f"/v2/{'groups' if scope == 'group' else 'users'}/{_segment(args.get('target'))}"


def _extract_file_info(result: Any) -> str:
    if isinstance(result, dict):
        for key in ("file_info", "fileInfo"):
            value = result.get(key)
            if isinstance(value, str) and value:
                return value
        data = result.get("data")
        if isinstance(data, dict):
            for key in ("file_info", "fileInfo"):
                value = data.get(key)
                if isinstance(value, str) and value:
                    return value
    raise ValueError("upload response is missing file_info")


def _reply_fields(value: dict[str, Any], state: dict[str, Any], account: str) -> dict[str, Any]:
    if not value.get("replyTo"):
        return {}
    reply_to = c.need(value.get("replyTo"), "replyTo")
    sequence = sum(
        1
        for item in state.get("outbox", [])
        if item.get("account") == account and item.get("replyTo") == reply_to
    ) + 1
    return {"msg_id": reply_to, "msg_seq": sequence}


QQ_FIELDS = ("text", "image", "video", "audio", "file", "fileInfo")


def _send(
    account: str,
    config: dict[str, Any],
    value: dict[str, Any],
    state: dict[str, Any],
    turn: str | None,
) -> dict[str, Any]:
    value = {**value, "target": c.channel_target(value)}
    c.need(value.get("target"), "target")
    if not value.get("scope") and isinstance(state.get("conversations"), dict):
        conversation = state["conversations"].get(f"{account}:{value['target']}")
        if isinstance(conversation, dict) and conversation.get("scope"):
            value["scope"] = conversation["scope"]
    provided = c.content_fields(value, QQ_FIELDS)
    parts: list[dict[str, Any]] = []
    for kind in provided:
        reply = _reply_fields(value, state, account)
        if kind == "text":
            body: dict[str, Any] = {"content": c.need(value.get("text"), "text"), "msg_type": 0, **reply}
            send_call = lambda body=body: api(account, config, f"{_target_path(value)}/messages", "POST", body)
        elif kind == "fileInfo":
            body = {"msg_type": 7, "media": {"file_info": c.need(value.get("fileInfo"), "fileInfo")}, **reply}
            send_call = lambda body=body: api(account, config, f"{_target_path(value)}/messages", "POST", body)
        else:
            file_types = {"image": 1, "video": 2, "audio": 3, "file": 4}
            upload_body: dict[str, Any] = {
                "file_type": file_types[kind],
                "srv_send_msg": False,
                "url": c.need(value.get(kind), kind),
            }
            if value.get("fileName") is not None:
                upload_body["file_name"] = c.need(value.get("fileName"), "fileName")

            def send_call(upload_body=upload_body, reply=reply) -> Any:
                upload = api(account, config, f"{_target_path(value)}/files", "POST", upload_body)
                file_info = _extract_file_info(upload)
                media_body = {"msg_type": 7, "media": {"file_info": file_info}, **reply}
                return api(account, config, f"{_target_path(value)}/messages", "POST", media_body)

        receipt = c.send_receipt(
            PLUGIN,
            account,
            value,
            state,
            send_call,
            turn=turn,
        )
        receipt["replyTo"] = value.get("replyTo")
        parts.append(receipt)
        if c.receipt_status(receipt)[0] != "ok":
            break
    aggregate = c.aggregate_receipts(parts, len(provided))
    aggregate["replyTo"] = value.get("replyTo")
    # Include the route actually used on the returned receipt without altering
    # the part receipts already stored in the outbox.
    aggregate["scope"] = value.get("scope") or "user"
    if c.receipt_status(aggregate)[0] == "ok":
        _record_outbound(account, str(value["target"]), state)
    return aggregate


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
    owns_state = state is None
    with STATE_LOCK:
        if owns_state:
            state = c.load_state(PDIR, SEED)
        receipt = _send(account, config, value, state, turn)
        if owns_state:
            c.save_state(PDIR, state)
    return receipt


def send_job(account: str, config: dict[str, Any], job: dict[str, Any]) -> dict[str, Any]:
    return send(account, config, job.get("peer"), job.get("message") or {})


def listen(account: str, config: dict[str, Any]) -> None:
    def stop_listener(signum: int, frame: Any) -> None:
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, stop_listener)
    access_token = token(account, config)
    gateway = c.http_json(
        f"{config.get('baseURL') or 'https://api.sgroup.qq.com'}/gateway/bot",
        headers={"authorization": f"QQBot {access_token}"},
    )
    ws = WebSocket(c.need(gateway.get("url") if isinstance(gateway, dict) else None, "QQ gateway url"))
    sequence: int | None = None
    stop = threading.Event()
    heartbeat: threading.Timer | None = None

    def beat(interval_ms: int) -> None:
        if stop.is_set():
            return
        try:
            ws.send_text(json.dumps({"op": 1, "d": sequence}))
        except OSError:
            return
        timer = threading.Timer(interval_ms / 1000.0, beat, args=(interval_ms,))
        timer.daemon = True
        timer.start()
        nonlocal heartbeat
        heartbeat = timer

    try:
        while True:
            frame = json.loads(ws.recv_text())
            if frame.get("s") is not None:
                sequence = frame["s"]
            op = frame.get("op")
            if op == 10:
                interval = int((frame.get("d") or {}).get("heartbeat_interval") or 30000)
                beat(interval)
                ws.send_text(
                    json.dumps(
                        {
                            "op": 2,
                            "d": {"token": f"QQBot {access_token}", "intents": 1 << 25, "shard": [0, 1]},
                        }
                    )
                )
            elif op == 0 and frame.get("t") == "READY":
                print(json.dumps({"connected": True, "account": account}), flush=True)
            elif op == 0 and frame.get("t") in ALLOWED_EVENTS:
                meta = event_meta(frame)
                if meta:
                    with STATE_LOCK:
                        state = c.load_state(PDIR, SEED)
                        result = delivery.receive(
                            PLUGIN, account, meta, frame, state, lambda: _default_delivery(account, meta),
                            description=message_content_text(frame),
                        )
                        if result is None:
                            continue
                        c.save_state(PDIR, state)
                    print(json.dumps(result, ensure_ascii=False), flush=True)
            elif op in (7, 9):
                raise RuntimeError("QQ gateway requested a new connection; restart listen")
    finally:
        stop.set()
        if heartbeat is not None:
            heartbeat.cancel()
        ws.close()


def execute(op: str, args: dict[str, Any], state: dict[str, Any], ctx: c.Ctx) -> Any:
    account, config = c.account_of(PLUGIN, args, ctx)
    if op == "send":
        return send(account, config, None, args, state=state, turn=ctx.turn)
    if op == "receive":
        raw = args.get("event") if isinstance(args.get("event"), dict) else args
        meta = event_meta(raw)
        if not meta:
            raise ValueError("event is missing event id or target")
        return delivery.receive(
            PLUGIN, account, meta, raw, state, lambda: _default_delivery(account, meta),
            description=message_content_text(raw),
        ) or {"ignored": True}
    if op == "listen":
        listen(account, config)
        return ""
    if op == "verify":
        return verify(account, config)
    if op == "bot":
        return api(account, config, "/users/@me")
    if op == "user":
        return api(account, config, f"/v2/users/{_segment(args.get('target'))}/info")
    if op == "group":
        return api(account, config, f"/v2/groups/{_segment(args.get('target'))}/info")
    if op == "members":
        query = {"limit": str(args.get("limit") or 100)}
        if args.get("after"):
            query["after"] = str(args["after"])
        return api(
            account, config, f"/v2/groups/{_segment(args.get('target'))}/members?{urllib.parse.urlencode(query)}"
        )
    if op == "member":
        return api(
            account,
            config,
            f"/v2/groups/{_segment(args.get('target'))}/members/{_segment(args.get('user'))}",
        )
    if op == "recall":
        return api(account, config, f"{_target_path(args)}/messages/{_segment(args.get('messageId'))}", "DELETE")
    if op == "upload":
        return api(
            account,
            config,
            f"{_target_path(args)}/files",
            "POST",
            {
                "file_type": args.get("fileType"),
                "srv_send_msg": False,
                "url": args.get("url"),
                "file_data": args.get("fileData"),
                "file_name": args.get("fileName"),
            },
        )
    if op == "media":
        body: dict[str, Any] = {"msg_type": 7, "media": {"file_info": c.need(args.get("fileInfo"), "fileInfo")}}
        if args.get("replyTo"):
            body["msg_id"] = args["replyTo"]
        receipt = c.send_receipt(
            PLUGIN,
            account,
            args,
            state,
            lambda: api(account, config, f"{_target_path(args)}/messages", "POST", body),
            turn=ctx.turn,
        )
        if c.receipt_status(receipt)[0] == "ok":
            _record_outbound(account, c.channel_target(args), state)
        return receipt
    raise ValueError(f"Unknown qq operation: {op}")


def system(state: dict[str, Any], data: dict[str, Any], _ctx: c.Ctx) -> str:
    return ""


def verify(account: str, config: dict[str, Any]) -> dict[str, Any]:
    credential = credentials(account)
    access_token = token(account, config, credential)
    gateway = c.http_json(
        f"{config.get('baseURL') or 'https://api.sgroup.qq.com'}/gateway/bot",
        headers={"authorization": f"QQBot {access_token}"},
    )
    c.need(gateway.get("url") if isinstance(gateway, dict) else None, "QQ gateway URL")
    return {"ok": True, "account": account, "appId": credential["appId"], "gateway": True}


def account_profile(account: str, config: dict[str, Any]) -> dict[str, Any]:
    if not config:
        raise ValueError("QQ account is not configured")
    profile = api(account, config, "/users/@me")
    if not isinstance(profile, dict):
        raise ValueError("QQ bot profile is missing")
    name = profile.get("username") or profile.get("nickname") or profile.get("name")
    return c.account_profile("QQ", name)




def run_agent_operation(op: str) -> int:
    return c.run_operation(PLUGIN, PDIR, SEED, op, execute)


def main() -> int:
    if sys.argv[1:2] == ["worker"]:
        try:
            return c.worker_entry(PLUGIN, PDIR, listen, send_job)
        except Exception as exc:  # noqa: BLE001
            print(f"error: {exc}", file=sys.stderr)
            return 1
    if sys.argv[1:2] == ["_account"]:
        return c.run_account_hook(PLUGIN, PDIR, account_profile)
    if sys.argv[1:2] in (["--help"], ["-h"], ["help"]):
        print(c.runtime_help_text(PLUGIN, RUNTIME_OPS))
        return 0
    return c.run_domain(
        PLUGIN,
        PDIR,
        SEED,
        OPS,
        execute,
        system,
        extra_help="",
    )


if __name__ == "__main__":
    raise SystemExit(main())
