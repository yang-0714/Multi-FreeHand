#!/usr/bin/env python3
"""Lark channel plugin CLI: runtime listeners, channel worker, and send."""

from __future__ import annotations

import json
import os
import queue
import signal
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from channel.lark.store import ensure_lark_cli_store
from _shared import common as c  # noqa: E402
from _shared import platform_compat as fcntl
from _shared import delivery

PLUGIN = "lark"
PDIR = Path(__file__).resolve().parent
CLI_HELP = "`multi-freehand plugin lark --help`"
OPS = {
    "send": "通过 lark-cli im +messages-send 发送消息给 chat_id（text/markdown/image/file/video/audio/content）。",
    "receive": "运行期：接收一条飞书原生事件信封。",
    "listen": "运行期：启动 lark-cli 长连接消息与表情回应事件流；独立前台进程。",
    "webhook": "运行期：启动飞书原生 webhook 接收服务。",
    "verify": "测试飞书机器人凭证是否可用，返回机器人名称。",
}
MESSAGE_EVENT = "im.message.receive_v1"
REACTION_EVENT = "im.message.reaction.created_v1"
EVENT_KEYS = (MESSAGE_EVENT, REACTION_EVENT)
SEED = c.channel_seed()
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


def _record_outbound(account: str, chat_id: str) -> None:
    path = _recent_sends_path(account)
    if path is None:
        return
    state = c.load_state(PDIR, SEED)
    conversations = state.get("conversations") if isinstance(state, dict) else None
    conversation = conversations.get(f"{account}:{chat_id}") if isinstance(conversations, dict) else None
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


def event_meta(row: Any) -> dict[str, Any] | None:
    """Read only the current lark-cli event consume top-level schema."""
    if not isinstance(row, dict) or row.get("type") != "im.message.receive_v1":
        return None
    if row.get("sender_type") in ("bot", "app"):
        return None
    message_id = row.get("message_id")
    chat_id = row.get("chat_id")
    if not isinstance(message_id, str) or not message_id or not isinstance(chat_id, str) or not chat_id:
        return None
    return {
        "id": message_id,
        "target": chat_id,
        "sender": row.get("sender_id"),
        "scope": row.get("chat_type"),
        "mentions": row.get("mentions"),
    }


def native_event_meta(row: Any) -> dict[str, Any] | None:
    """Read Feishu's native event envelope for receive/webhook, not CLI consume."""
    if not isinstance(row, dict):
        return None
    event = row.get("event")
    if not isinstance(event, dict):
        return None
    message = event.get("message")
    if not isinstance(message, dict):
        return None
    sender = event.get("sender") if isinstance(event.get("sender"), dict) else {}
    if sender.get("sender_type") in ("bot", "app"):
        return None
    message_id = message.get("message_id")
    chat_id = message.get("chat_id")
    if not isinstance(message_id, str) or not message_id or not isinstance(chat_id, str) or not chat_id:
        return None
    sender_id = sender.get("sender_id") if isinstance(sender.get("sender_id"), dict) else {}
    return {
        "id": message_id,
        "target": chat_id,
        "sender": sender_id.get("open_id"),
        "scope": message.get("chat_type"),
        "mentions": message.get("mentions"),
    }


def reaction_event_meta(row: Any) -> dict[str, Any] | None:
    """Read the V2 im.message.reaction.created_v1 envelope emitted by lark-cli."""
    if not isinstance(row, dict):
        return None
    header = row.get("header")
    event = row.get("event")
    if not isinstance(header, dict) or not isinstance(event, dict):
        return None
    if header.get("event_type") != REACTION_EVENT:
        return None
    event_id = header.get("event_id")
    message_id = event.get("message_id")
    operator_type = event.get("operator_type")
    reaction = event.get("reaction_type")
    user = event.get("user_id")
    emoji_type = reaction.get("emoji_type") if isinstance(reaction, dict) else None
    open_id = user.get("open_id") if isinstance(user, dict) else None
    if operator_type != "user":
        return None
    if not isinstance(event_id, str) or not event_id:
        return None
    if not isinstance(message_id, str) or not message_id:
        return None
    if not isinstance(emoji_type, str) or not emoji_type:
        return None
    if not isinstance(open_id, str) or not open_id:
        return None
    return {
        "event_id": event_id,
        "message_id": message_id,
        "sender": open_id,
        "emoji_type": emoji_type,
    }


def _credential(account: str) -> dict[str, Any]:
    return c.read_channel_credential(PDIR, account)


def _cli_command_env(account: str, config: dict[str, Any]) -> tuple[list[str], dict[str, str]]:
    command = list(config.get("cli") or ["lark-cli"])
    cli_env = config.get("cliEnv") if isinstance(config.get("cliEnv"), dict) else {}
    credential = _credential(account)
    app_id = c.need(credential.get("appId"), "Lark App ID")
    app_secret = c.need(credential.get("appSecret"), "Lark App Secret")
    config_dir, home_dir = ensure_lark_cli_store(
        c.home(), account, command, cli_env, app_id, app_secret
    )
    env = {
        **os.environ,
        **{str(key): str(value) for key, value in cli_env.items()},
        "HOME": str(home_dir),
        "LARKSUITE_CLI_CONFIG_DIR": str(config_dir),
        "LARK_CHANNEL": "1",
    }
    for key in ("LARK_CHANNEL_CONFIG", "LARKSUITE_CLI_APP_ID", "LARKSUITE_CLI_APP_SECRET"):
        env.pop(key, None)
    if os.name == "nt":
        env["USERPROFILE"] = str(home_dir)
    return fcntl.command_argv(command, env), env


def lark_api(config: dict[str, Any], credential: dict[str, Any], path: str, method: str = "GET", body: Any = None) -> Any:
    base = str(config.get("baseURL") or "https://open.feishu.cn/open-apis").rstrip("/")
    auth = c.http_json(
        f"{base}/auth/v3/tenant_access_token/internal",
        method="POST",
        headers={"content-type": "application/json"},
        body={
            "app_id": c.need(credential.get("appId"), "Lark App ID"),
            "app_secret": c.need(credential.get("appSecret"), "Lark App Secret"),
        },
    )
    token = c.need(auth.get("tenant_access_token") if isinstance(auth, dict) else None, "tenant_access_token")
    return c.http_json(
        f"{base}{path}",
        method=method,
        headers={"authorization": f"Bearer {token}", "content-type": "application/json"},
        body=body,
    )


LARK_FIELDS = ("text", "markdown", "image", "file", "video", "audio", "content")


def _message_cli_args(value: dict[str, Any], kind: str) -> list[str]:
    if kind == "content":
        content = value.get("content")
        if not isinstance(content, (dict, list)):
            raise ValueError("content must be a JSON object")
        args = ["--content", json.dumps(content, ensure_ascii=False, separators=(",", ":"))]
        if value.get("msgType") is not None:
            msg_type = c.need(value.get("msgType"), "msgType")
            args.extend(["--msg-type", msg_type])
        return args
    raw = c.need(value.get(kind), kind)
    if kind == "video":
        cover = c.need(value.get("videoCover"), "videoCover")
        return ["--video", raw, "--video-cover", cover]
    return [f"--{kind}", raw]


def _send_one(
    account: str,
    config: dict[str, Any],
    chat_id: str,
    value: dict[str, Any],
    kind: str,
) -> dict[str, Any]:
    message_args = _message_cli_args(value, kind)
    command, env = _cli_command_env(account, config)
    argv = [*command, "im", "+messages-send", "--as", "bot", "--chat-id", chat_id, *message_args]
    receipt: dict[str, Any] = {
        "account": account,
        "target": chat_id,
        "text": value.get("text"),
        "at": c.now_ms(),
        "sent": "unknown",
    }
    try:
        proc = subprocess.run(argv, env=env, capture_output=True, text=True, encoding="utf-8", timeout=30)
    except Exception as exc:  # noqa: BLE001
        receipt["error"] = str(exc)
        return receipt
    detail = (proc.stderr or proc.stdout).strip()
    if proc.returncode != 0:
        receipt["sent"] = False
        receipt["error"] = detail or f"lark-cli exited {proc.returncode}"
        receipt["exit_code"] = proc.returncode
        return receipt
    try:
        payload = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError:
        receipt["error"] = "lark-cli returned no JSON receipt"
        return receipt
    if isinstance(payload, dict):
        if payload.get("code") not in (None, 0):
            receipt["sent"] = False
            receipt["error"] = str(payload.get("msg") or payload.get("message") or payload)
            receipt["result"] = payload
            return receipt
        message_id = c.extract_message_id(payload)
        receipt["messageId"] = message_id
        receipt["sent"] = True if message_id else "unknown"
        receipt["result"] = payload
        if not message_id:
            receipt["error"] = "lark-cli receipt has no message_id"
        return receipt
    receipt["error"] = "invalid lark-cli JSON receipt"
    return receipt


def send(
    account: str,
    config: dict[str, Any],
    peer: str | None,
    message: dict[str, Any],
    *,
    job: dict[str, Any] | None = None,
) -> dict[str, Any]:
    value = dict(message) if isinstance(message, dict) else {}
    target = peer or value.get("target") or (job or {}).get("peer")
    chat_id = c.need(c.channel_target({**value, "target": target or ""}), "target")
    provided = c.content_fields(value, LARK_FIELDS)
    parts: list[dict[str, Any]] = []
    for kind in provided:
        receipt = _send_one(account, config, chat_id, value, kind)
        parts.append(receipt)
        if c.receipt_status(receipt)[0] != "ok":
            break
    receipt = c.aggregate_receipts(parts, len(provided))
    if c.receipt_status(receipt)[0] == "ok":
        _record_outbound(account, chat_id)
    return receipt


def send_job(account: str, config: dict[str, Any], job: dict[str, Any]) -> dict[str, Any]:
    return send(account, config, job.get("peer"), job.get("message") or {}, job=job)


def resolve_message_chat(account: str, config: dict[str, Any], message_id: str) -> str:
    command, env = _cli_command_env(account, config)
    proc = subprocess.run(
        [*command, "api", "GET", f"/open-apis/im/v1/messages/{message_id}", "--as", "bot"],
        env=env,
        capture_output=True,
        text=True, encoding="utf-8",
        timeout=10,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise RuntimeError(detail or f"lark-cli exited {proc.returncode}")
    try:
        payload = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid lark-cli output: {exc}") from None
    if not isinstance(payload, dict) or payload.get("code") != 0:
        raise ValueError(f"lark-cli could not resolve message {message_id}")
    items = (payload.get("data") or {}).get("items")
    item = items[0] if isinstance(items, list) and items and isinstance(items[0], dict) else None
    chat_id = item.get("chat_id") if isinstance(item, dict) else None
    if not isinstance(chat_id, str) or not chat_id:
        raise ValueError(f"lark-cli returned no chat_id for message {message_id}")
    return chat_id


_bot_ids: dict[tuple[str, str], str] = {}


def bot_open_id(account: str, config: dict) -> str:
    credential = _credential(account)
    key = (config.get("baseURL") or "", credential["appId"])
    if key not in _bot_ids:
        info = lark_api(config, credential, "/bot/v3/info")
        _bot_ids[key] = c.need((info.get("bot") or {}).get("open_id"), "bot open_id")
    return _bot_ids[key]


def resolve_message_mentions(account: str, config: dict[str, Any], message_id: str) -> list[dict[str, Any]]:
    payload = lark_api(config, _credential(account), f"/im/v1/messages/{message_id}")
    if not isinstance(payload, dict) or payload.get("code") not in (None, 0):
        detail = payload.get("msg") if isinstance(payload, dict) else payload
        raise ValueError(f"lark API could not resolve message {message_id}: {detail}")
    data = payload.get("data") if isinstance(payload, dict) else None
    items = data.get("items") if isinstance(data, dict) else None
    item = items[0] if isinstance(items, list) and items and isinstance(items[0], dict) else None
    if not isinstance(item, dict):
        raise ValueError(f"lark API returned no message for {message_id}")
    mentions = item.get("mentions")
    if not isinstance(mentions, list):
        return []
    return [mention for mention in mentions if isinstance(mention, dict)]


def _with_message_mentions(
    account: str, config: dict[str, Any], meta: dict[str, Any], message_id: str
) -> dict[str, Any]:
    if isinstance(meta.get("mentions"), list):
        return meta
    try:
        mentions = resolve_message_mentions(account, config, message_id)
    except Exception as exc:  # noqa: BLE001
        print(
            f"lark mention lookup failed for {message_id}: {exc.__class__.__name__}: {exc}",
            file=sys.stderr,
            flush=True,
        )
        mentions = []
    return {**meta, "mentions": mentions}


def resolve_chat_scope(account: str, config: dict[str, Any], chat_id: str) -> str:
    info = lark_api(config, _credential(account), f"/im/v1/chats/{chat_id}")
    data = info.get("data") if isinstance(info, dict) else None
    mode = data.get("chat_mode") if isinstance(data, dict) else None
    if mode == "p2p":
        return "p2p"
    if isinstance(mode, str) and mode:
        return "group"
    raise ValueError(f"lark API returned no chat_mode for chat {chat_id}")


def _default_delivery(account: str, config: dict[str, Any], meta: dict[str, Any]) -> str:
    ids = set()
    for mention in meta.get("mentions") or []:
        ident = mention.get("id") if isinstance(mention, dict) else None
        open_id = ident.get("open_id") if isinstance(ident, dict) else ident
        if isinstance(open_id, str) and open_id:
            ids.add(open_id)
    if ids and bot_open_id(account, config) in ids:
        return "steer"
    sender = meta.get("sender")
    if _sent_within(account, sender, REMIND_SEND_MS):
        return "remind"
    if meta.get("scope") == "p2p":
        return "queue"
    if _sent_within(account, sender, RECENT_SEND_MS):
        return "queue"
    return "none"


def receive_message(account: str, config: dict, meta: dict, raw: dict, state: dict) -> Any:
    return delivery.receive(PLUGIN, account, meta, raw, state, lambda: _default_delivery(account, config, meta))


def deliver_event(
    account: str,
    config: dict[str, Any],
    event_key: str,
    raw: Any,
    state: dict[str, Any],
) -> Any:
    if event_key == MESSAGE_EVENT:
        meta = event_meta(raw)
        if not meta:
            return None
        meta = _with_message_mentions(account, config, meta, meta["id"])
        return receive_message(account, config, meta, raw, state)
    if event_key == REACTION_EVENT:
        meta = reaction_event_meta(raw)
        if not meta:
            return None
        chat_id = resolve_message_chat(account, config, meta["message_id"])
        reaction_meta = {
            "id": meta["event_id"],
            "target": chat_id,
            "sender": meta["sender"],
            "scope": resolve_chat_scope(account, config, chat_id),
        }
        return delivery.receive(
            PLUGIN, account, reaction_meta, raw, state,
            lambda: _default_delivery(account, config, reaction_meta),
        )
    raise ValueError(f"Unknown lark event key: {event_key}")


def listen_events(account: str, config: dict[str, Any]) -> None:
    def stop_listener(signum: int, frame: Any) -> None:
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, stop_listener)
    command, env = _cli_command_env(account, config)
    processes: dict[str, subprocess.Popen[str]] = {}
    ready_flags: dict[str, threading.Event] = {}
    events: queue.Queue[tuple[str, Any]] = queue.Queue()

    def pump_stderr(key: str, proc: subprocess.Popen[str], ready: threading.Event) -> None:
        assert proc.stderr is not None
        for line in proc.stderr:
            sys.stderr.write(line)
            sys.stderr.flush()
            if f"[event] ready event_key={key}" in line:
                ready.set()

    def pump_stdout(key: str, proc: subprocess.Popen[str]) -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                raw = json.loads(line)
            except json.JSONDecodeError:
                continue
            events.put((key, raw))
        events.put((key, None))

    try:
        for key in EVENT_KEYS:
            args = [*command[1:], "event", "consume", key, "--as", "bot"]
            proc = subprocess.Popen(
                [command[0], *args],
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True, encoding="utf-8",
                bufsize=1,
            )
            ready = threading.Event()
            processes[key] = proc
            ready_flags[key] = ready
            threading.Thread(
                target=pump_stderr, args=(key, proc, ready), daemon=True
            ).start()
        for key, proc in processes.items():
            while not ready_flags[key].wait(0.2):
                if proc.poll() is not None:
                    raise RuntimeError(f"lark-cli closed before ready: {proc.returncode}")
        for key, proc in processes.items():
            threading.Thread(target=pump_stdout, args=(key, proc), daemon=True).start()
        state = c.load_state(PDIR, SEED)
        active = len(processes)
        while active:
            key, raw = events.get()
            if raw is None:
                active -= 1
                continue
            try:
                result = deliver_event(account, config, key, raw, state)
            except Exception as exc:  # noqa: BLE001
                print(
                    f"lark event error: {exc.__class__.__name__}: {exc}",
                    file=sys.stderr,
                    flush=True,
                )
                continue
            if result is not None:
                print(json.dumps(result, ensure_ascii=False), flush=True)
                c.save_state(PDIR, state)
    finally:
        for proc in processes.values():
            try:
                if proc.stdin:
                    proc.stdin.close()
            except OSError:
                pass
        for proc in processes.values():
            if proc.poll() is not None:
                continue
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                try:
                    proc.terminate()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    pass


def webhook(account: str, args: dict[str, Any], config: dict[str, Any]) -> None:
    path = config.get("webhookPath") or "/events"
    credential = _credential(account)
    token_value = credential.get("verificationToken")
    expected = token_value if isinstance(token_value, str) and token_value else None

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *values: Any) -> None:
            sys.stderr.write("[lark] " + (fmt % values) + "\n")

        def respond(self, status: int, payload: Any) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self) -> None:  # noqa: N802
            if self.path != path:
                self.respond(404, {})
                return
            try:
                length = int(self.headers.get("content-length") or "0")
                if length > 1048576:
                    raise ValueError("Event body exceeds 1 MiB")
                event = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
                token = None
                if isinstance(event, dict):
                    header = event.get("header") if isinstance(event.get("header"), dict) else {}
                    token = header.get("token") or event.get("token")
                if expected and token != expected:
                    self.respond(403, {})
                    return
                if isinstance(event, dict) and event.get("encrypt"):
                    raise ValueError("Encrypted events require the long-connection adapter")
                if isinstance(event, dict) and event.get("challenge"):
                    self.respond(200, {"challenge": event["challenge"]})
                    return
                meta = native_event_meta(event)
                if not meta:
                    self.respond(200, {"ignored": True})
                    return
                state = c.load_state(PDIR, SEED)
                result = receive_message(account, config, meta, event, state)
                if result is not None:
                    c.save_state(PDIR, state)
                self.respond(200, result or {"ignored": True})
            except Exception as exc:  # noqa: BLE001
                self.respond(400, {"error": str(exc)})

    server = ThreadingHTTPServer(
        (config.get("webhookHost") or "127.0.0.1", int(args.get("port") or config.get("webhookPort") or 4320)),
        Handler,
    )
    print(json.dumps({"listening": server.server_address}, ensure_ascii=False), flush=True)
    try:
        server.serve_forever()
    finally:
        server.server_close()


def verify(account: str, config: dict[str, Any]) -> dict[str, Any]:
    credential = _credential(account)
    info = lark_api(config, credential, "/bot/v3/info")
    bot = info.get("bot") if isinstance(info, dict) else None
    return {
        "ok": True,
        "account": account,
        "appId": credential["appId"],
        "botName": bot.get("app_name") if isinstance(bot, dict) else None,
    }


def execute(op: str, args: dict[str, Any], state: dict[str, Any], ctx: c.Ctx) -> Any:
    account, config = c.account_of(PLUGIN, args, ctx)
    if op == "verify":
        return verify(account, config)
    if op == "send":
        return send(account, config, None, args, job=args)
    if op == "receive":
        raw = args.get("event") if isinstance(args.get("event"), dict) else args
        meta = native_event_meta(raw)
        if not meta:
            raise ValueError("native event requires event.message.message_id and event.message.chat_id")
        return receive_message(account, config, meta, raw, state) or {"ignored": True}
    if op == "listen":
        listen_events(account, config)
        return ""
    if op == "webhook":
        webhook(account, args, config)
        return ""
    raise ValueError(f"Unknown lark operation: {op}")


def system(state: dict[str, Any], data: dict[str, Any], _ctx: c.Ctx) -> str:
    return c.channel_system(CLI_HELP)


def account_profile(account: str, config: dict[str, Any]) -> dict[str, Any]:
    if not config:
        raise ValueError("Lark account is not configured")
    command, env = _cli_command_env(account, config)
    proc = subprocess.run(
        [*command, "api", "GET", "/open-apis/bot/v3/info", "--as", "bot"],
        env=env,
        capture_output=True,
        text=True, encoding="utf-8",
        timeout=10,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise RuntimeError(detail or f"lark-cli exited {proc.returncode}")
    try:
        payload = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid lark-cli output: {exc}") from None
    bot = payload.get("bot") if isinstance(payload, dict) else None
    name = bot.get("app_name") if isinstance(bot, dict) else None
    return c.account_profile("飞书", name)


HELP_EXTRA = """Operation details:
  Common:
    Arguments are one JSON object (pass "-" to read it from stdin). Output is JSON on stdout; errors go to stderr
    with exit 1. account? defaults to the current Chat's account on lark, otherwise "default".
    These receive/listen/webhook operations are runtime entry points; agents normally use lark-cli for channel actions.

  send
    Send a message through `lark-cli im +messages-send --as bot --chat-id <chat_id>`.
    args: target (required) - chat_id or "channel:lark:<account>:<chat_id>"; any combination of text, markdown,
      image (url/key/path), file (url/key/path), video (requires videoCover), audio, content (JSON object,
      optional msgType), sent as separate messages in that order.
    returns receipt {"account", "target", "text", "at", "sent": true|false|"unknown", "messageId"?, "result"?/"error"?};
      multiple content fields also return "messageIds" and "parts".

  receive
    Deliver one native Feishu event envelope unchanged to the Chat bound to account.
    args: account? string; event? object (if omitted, the JSON object itself is treated as the event).
    This native-protocol entry requires event.message.message_id and event.message.chat_id.
    It does not accept CLI consume output or legacy id/target payloads. Bot/app senders are ignored.
    returns: runtime channel_receive response, {"ignored": true} for none, or {"duplicate": true, "id": "..."}.

  listen
    Foreground listener: runs `lark-cli event consume ... --as bot` for `im.message.receive_v1` and
    `im.message.reaction.created_v1`, prints one JSON inbox result per inbound message or reaction, and stops on
    SIGTERM. args: {"account?": "..."}.
    Message events accept only flat type=im.message.receive_v1 payloads with top-level message_id and chat_id;
    metadata reads sender_id and chat_type; when the long-connection payload lacks structured mentions, the
    native Feishu message API is read by message_id to resolve them.
    Reaction events accept only the V2 im.message.reaction.created_v1 envelope from user operators; the target
    chat and its p2p/group scope are resolved from the reacted message_id before delivery, then sender rules and
    the same default delivery rules as ordinary messages apply.
    Reads cli / cliEnv from plugins/channel/lark/state/config.json; cli defaults to ["lark-cli"]. App credentials come from
    plugins/channel/lark/state/accounts/<account>.json and are injected as LARKSUITE_CLI_APP_ID / LARKSUITE_CLI_APP_SECRET.

  webhook
    Run a local HTTP native Feishu webhook receiver in the foreground and deliver events unchanged.
    This entry parses the native event.message envelope independently from the CLI-only listener.
    It does not accept CLI output or legacy id/target payloads.
    args: account? string; port? number (overrides config webhookPort).
    Defaults: host 127.0.0.1, port 4320, path /events (webhookHost / webhookPort / webhookPath).
    If verificationToken is configured in plugins/channel/lark/state/accounts/<account>.json, event header.token (or token)
    must match it.
    Answers {"challenge": "..."}; encrypted events are rejected. Prints {"listening": [host, port]} when ready.

  verify
    Test the Lark bot credentials against the tenant access token and bot info APIs.
    args: {"account?": "..."}. returns {"ok": true, "account", "appId", "botName"}.

Channel actions (messages, chats, history, members, etc.):
  Use `lark-cli` directly; lark-cli runs in the current Lark Chat account's configured environment (cli/cliEnv).
    bash: lark-cli --help ; lark-cli im --help ; lark-cli im <subcommand> --help
    example: lark-cli im +messages-send --as bot --chat-id <chat_id> --text "hello"
  The message tool targets channel:lark:<account>[:<chat_id>] with a structured message map containing
  any combination of text, markdown, image, file, video (+ videoCover), audio, or content (+ msgType);
  the channel worker sends each content field through lark-cli in that order.
  A channel target has no expect map; timeout_s waits for any inbound reply from the same peer.

Configuration (plugins/channel/lark/state/config.json):
  accounts.<account>: {title, cli (default ["lark-cli"]), cliEnv, webhookHost, webhookPort,
    webhookPath, baseURL}.
  Account defaults to the current Chat's account on lark, otherwise "default".
  Credentials live in plugins/channel/lark/state/accounts/<account>.json: {appId, appSecret, verificationToken?}.

Runtime-only operations: system, worker (not agent commands).""" + delivery.help_text(
    PLUGIN,
    "chat_id -> sender open_id",
    '| oc_chat | ou_sender | remind |',
)


def main() -> int:
    if sys.argv[1:2] == ["worker"]:
        try:
            return c.worker_entry(PLUGIN, PDIR, listen_events, send_job)
        except Exception as exc:  # noqa: BLE001
            print(f"error: {exc}", file=sys.stderr)
            return 1
    if sys.argv[1:2] == ["_account"]:
        return c.run_account_hook(PLUGIN, PDIR, account_profile)
    return c.run_domain(
        PLUGIN,
        PDIR,
        SEED,
        OPS,
        execute,
        system,
        extra_help=HELP_EXTRA,
    )


if __name__ == "__main__":
    raise SystemExit(main())
