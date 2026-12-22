#!/usr/bin/env python3
"""Boss 直聘渠道：独立浏览器登录、会话收发与增量同步，兼容本地快照。"""
from __future__ import annotations

import hashlib
import json
import math
import os
import queue
import random
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

REPO_PLUGINS = Path(__file__).resolve().parents[2]
PDIR = Path(__file__).resolve().parent
if str(REPO_PLUGINS) not in sys.path:
    sys.path.insert(0, str(REPO_PLUGINS))
if str(PDIR) not in sys.path:
    sys.path.insert(0, str(PDIR))
from _shared import common as c  # noqa: E402
from _shared import delivery  # noqa: E402
from _shared import platform_compat as pc  # noqa: E402
import boss_safety  # noqa: E402

PLUGIN = "boss"
SEED = c.channel_seed()
OPS = {
    "preview": "Preview a user-supplied dsh-boss-job inbox JSON object; never reads a file or contacts Boss.",
    "import": "Import one explicitly selected stable conversation snapshot into the bound Chat.",
    "login-start": "生成当前账号的扫码登录图片。",
    "login-poll": "检查扫码状态并保存账号凭证。",
    "verify": "验证浏览器中的登录态。",
    "whoami": "读取登录账号。",
    "inbox": "读取会话列表及稳定 target；支持 page。",
    "thread": "读取指定 target 的最近消息。",
    "send": "向稳定 target 发送文本，返回标准渠道回执。",
    "sync": "增量接收消息；首次建立基线。",
    "resume": "人工核对不确定回执后恢复轮询/发送；不重试旧消息。",
    "browser-close": "关闭本账号独立浏览器，保留登录资料。",
    "verification-shot": "返回账号浏览器当前页面（含安全验证页）的截图与文本。",
    "verification-click": "把坐标点击转发到账号浏览器，并返回点击后的页面截图。",
}
MAX_ITEMS = 50
MAX_TEXT = 500
MAX_NAME = 160
MAX_KEY = 160
MAX_PROVIDER_OUTPUT = 2 * 1024 * 1024
MAX_BATCH = 20
DEFAULT_INTERVAL_MS = 60000
POLL_FAILURE_LIMIT = 3
POLL_BACKOFF_MAX_MS = 30 * 60 * 1000


def client_for(account: str, config: dict[str, Any]):
    # 延迟加载，快照和帮助命令不依赖浏览器环境。
    if str(PDIR) not in sys.path:
        sys.path.insert(0, str(PDIR))
    from boss_browser import BossClient
    return BossClient(PDIR, account, config)


def _target(value: Any) -> tuple[str, str]:
    from urllib.parse import unquote
    if not isinstance(value, str) or not value.startswith("dm:"):
        raise ValueError("target must be dm:<bossId>:<jobId> from inbox; names/indices are unsupported")
    parts = value.split(":")
    if len(parts) != 3 or any(_strict_key(unquote(x)) is None for x in parts[1:]):
        raise ValueError("invalid stable conversation target")
    return unquote(parts[1]), unquote(parts[2])


def _live_peer(pair: tuple[str, str]) -> str:
    from urllib.parse import quote
    return "dm:" + ":".join(quote(x, safe="") for x in pair)


def _live_state(state: dict[str, Any], account: str) -> dict[str, Any]:
    return state.setdefault("liveAccounts", {}).setdefault(account, {})


def _checkpoint(state: dict[str, Any]) -> None:
    # 调用者持有统一 state_lock；副作用之前先落盘，进程退出也不会盲重试。
    c.write_json(c.state_path(PDIR), state)


def _send_stats(own: dict[str, Any], today: str) -> tuple[int, dict[str, Any]]:
    stats = own.get("sendStats") if isinstance(own.get("sendStats"), dict) else {}
    count = _count(stats.get("count")) if stats.get("day") == today else 0
    return count, stats


def _check_send_policy(config: dict[str, Any], own: dict[str, Any]) -> None:
    policy = boss_safety.send_policy(config)
    now = c.now_ms()
    today = boss_safety.day_key(now)
    count, stats = _send_stats(own, today)
    if count >= policy["maxDailySends"]:
        raise c.HttpError(f"Boss 每日发送已达上限（{policy['maxDailySends']}）；请明天再试", rejected=True)
    last_at, cooldown = stats.get("lastAt"), stats.get("cooldownMs")
    if (isinstance(last_at, (int, float)) and not isinstance(last_at, bool)
            and isinstance(cooldown, (int, float)) and not isinstance(cooldown, bool)):
        remaining = int(last_at) + int(cooldown) - now
        if remaining > 0:
            raise c.HttpError(f"Boss 发送过于频繁；请 {math.ceil(remaining / 1000)} 秒后再试", rejected=True)


def _record_send_success(config: dict[str, Any], own: dict[str, Any]) -> None:
    policy = boss_safety.send_policy(config)
    now = c.now_ms()
    today = boss_safety.day_key(now)
    count, _stats = _send_stats(own, today)
    low, high = policy["minSendIntervalMs"], policy["maxSendIntervalMs"]
    cooldown = low if high <= low else random.randint(low, high)
    own["sendStats"] = {"day": today, "count": count + 1, "lastAt": now, "cooldownMs": cooldown}


def _send_live(account: str, config: dict[str, Any], args: dict[str, Any],
               state: dict[str, Any], turn: str | None = None) -> dict[str, Any]:
    if str(args.get("target", "")).startswith("channel:"):
        address = c.parse_channel_target(args["target"])
        if address["channel"] != PLUGIN or address["account"] != account:
            raise ValueError("target belongs to a different channel/account")
    if any(args.get(key) is not None for key in ("image", "file", "audio", "video", "attachment")):
        raise ValueError("Boss send supports text only")
    value = {**args, "target": c.channel_target(args)}
    pair = _target(value["target"])
    if config.get("providerCommand"):
        raise ValueError("local snapshot provider does not support outbound sending")
    c.content_fields(value, ("text",))
    text = c.need(value.get("text"), "text")
    if len(text) > 5000:
        raise ValueError("text must be at most 5000 characters")
    own = _live_state(state, account)
    key = args.get("idempotencyKey")
    replay = isinstance(key, str) and bool(key.strip()) and any(
        isinstance(item, dict) and item.get("idempotencyKey") == key for item in own.get("outbox", []))
    if not replay:
        sensitive = boss_safety.classify_sensitive(text)
        if sensitive and args.get("confirmSensitive") is not True:
            raise c.HttpError(
                f"检测到敏感话题（{sensitive['label']}）；请人工接管后显式传入 confirmSensitive=true 再发送",
                rejected=True,
            )
        _check_send_policy(config, own)
    attempted = False

    def perform():
        nonlocal attempted
        if own.get("pendingSend"):
            raise c.HttpError("Prior send is unconfirmed; inspect the thread and explicitly resume", rejected=True)
        attempted = True
        own["pendingSend"] = {"target": value["target"], "at": c.now_ms()}
        _checkpoint(state)
        return client_for(account, config).send(*pair, text)

    receipt_args = {k: v for k, v in value.items() if k != "confirmSensitive"}
    result = c.send_receipt(PLUGIN, account, receipt_args, own, perform, turn=turn)
    if attempted and result.get("sent") is True:
        own.pop("pendingSend", None)
        if not result.get("replayed"):
            _record_send_success(config, own)
    # 明确拒绝只清理由本次创建的标志，不覆盖先前不确定发送。
    elif attempted and result.get("sent") is False:
        own.pop("pendingSend", None)
    _checkpoint(state)
    return result


def _inbox_signature(item: dict[str, Any]) -> str:
    msg_id = _text(item.get("lastMsgId"), 160)
    ts = item.get("lastTS")
    if msg_id or (isinstance(ts, (int, float)) and not isinstance(ts, bool) and ts):
        return json.dumps([msg_id, ts if isinstance(ts, (int, float)) and not isinstance(ts, bool) else 0],
                          ensure_ascii=False)
    return json.dumps([_text(item.get("lastMsg")), _text(item.get("lastTime"), 80),
                       _count(item.get("unreadCount"))], ensure_ascii=False)


def _poll_live(account: str, config: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    own = _live_state(state, account)
    blocked = own.get("blocked") if isinstance(own.get("blocked"), dict) else None
    if blocked:
        return {"paused": True, "blocked": True, "received": 0, "observed": 0,
                "reason": _text(blocked.get("reason"), 240)}
    if own.get("pendingReceive"):
        return {"paused": True, "received": 0, "reason": "Unconfirmed inbound receipt; inspect Chat then resume"}
    client = client_for(account, config)
    poll = config.get("poll") or {}
    baseline = not own.get("initialized")
    seen = own.setdefault("seen", [])
    marks = own.setdefault("inboxMarks", {})
    received = observed = 0
    # 分页游标跨轮推进，大收件箱不会永远卡在第一页。
    page = own.get("page", 1)
    try:
        inbox = client.inbox(page)
    except c.HttpError as exc:
        if exc.rejected:
            own["blocked"] = {"reason": _text(str(exc), 240), "at": c.now_ms()}
            _checkpoint(state)
            return {"paused": True, "blocked": True, "received": 0, "observed": 0,
                    "reason": own["blocked"]["reason"]}
        raise
    own.pop("blocked", None)
    own.pop("pollFailures", None)
    for item in inbox["items"]:
        pair = _stable_key(item)
        if pair is None:
            raise ValueError("Boss inbox lacks stable conversation IDs")
        peer = _live_peer(pair)
        signature = _inbox_signature(item)
        previous = marks.get(peer) if isinstance(marks.get(peer), dict) else {}
        replay = baseline and poll.get("replayUnread") is True and _count(item.get("unreadCount")) > 0
        # 只在会话最新消息变化时打开会话，未变化的会话不产生额外页面请求。
        if not baseline and previous.get("signature") == signature:
            continue
        marks[peer] = {"signature": signature, "lastMsgId": _text(item.get("lastMsgId"), 160)}
        if baseline and not replay:
            continue
        messages = client.thread(*pair)["messages"]
        allowed = None
        if replay:
            incoming = [m for m in messages if m.get("sender") == "hr"]
            unread = _count(item.get("unreadCount"))
            replay_ids = {m["id"] for m in incoming[-unread:]} if unread else set()
            window = messages
            allowed = lambda m: m.get("sender") == "hr" and m.get("id") in replay_ids
        else:
            boundary = _text(previous.get("lastMsgId"), 160)
            window = None
            if boundary:
                for index, message in enumerate(messages):
                    if message.get("id") == boundary:
                        window = messages[index + 1:]
                        break
            if window is None:
                # 旧消息已滚出页面时，退回到未读数或最新一条，避免把窗口里的历史消息当作新消息。
                unread = _count(item.get("unreadCount"))
                last_id = _text(item.get("lastMsgId"), 160)
                if unread:
                    incoming = [m for m in messages if m.get("sender") == "hr"]
                    replay_ids = {m["id"] for m in incoming[-unread:]}
                    window = messages
                    allowed = lambda m: m.get("sender") == "hr" and m.get("id") in replay_ids
                elif last_id and messages and messages[-1].get("id") == last_id:
                    window = messages[-1:]
                    allowed = lambda m: m.get("sender") == "hr"
                else:
                    window = []
            if allowed is None:
                allowed = lambda m: m.get("sender") == "hr"
        for message in window:
            if not isinstance(message.get("id"), str) or not message["id"]:
                raise ValueError("Boss message lacks stable ID; refusing unsafe deduplication")
            event = hashlib.sha256((peer + "\0" + message["id"]).encode()).hexdigest()
            if event in seen:
                continue
            observed += 1
            if not allowed(message):
                seen.append(event)
                continue
            raw = {**message, "bossId": pair[0], "jobId": pair[1], "target": peer,
                   "bossName": item.get("bossName", "")}
            sensitive = boss_safety.classify_sensitive(message.get("text"))
            if sensitive:
                raw["sensitiveTopic"] = sensitive
            mode = delivery.sender_rule(PLUGIN, account, peer, pair[0]) or "queue"
            meta = {"id": event, "target": peer, "sender": pair[0], "scope": "user"}
            delivery.archive(PLUGIN, account, meta, raw, mode)
            if mode != "none":
                own["pendingReceive"] = {"id": event, "target": peer, "at": c.now_ms()}
                _checkpoint(state)
                try:
                    result = c.ensure_chat_receive(PLUGIN, account, peer, raw, delivery=mode)
                except Exception:
                    return {"paused": True, "received": received, "observed": observed}
                if not _queue_confirmed(result, account, peer):
                    return {"paused": True, "received": received, "observed": observed}
                own.pop("pendingReceive", None)
                received += 1
                state.setdefault("conversations", {})[f"{account}:{peer}"] = {
                    "account": account, "target": peer, "sender": pair[0], "scope": "user", "lastAt": c.now_ms()}
            seen.append(event)
            _checkpoint(state)
    # 保留有界去重窗口；不会用时间/文本冒充平台消息 ID。
    del seen[:-10000]
    if inbox.get("hasMore"):
        own["page"] = page + 1
    else:
        own["page"] = 1
        own["initialized"] = True
    _checkpoint(state)
    return {"baseline": baseline, "received": received, "observed": observed, "nextPage": own["page"]}


def _poll_once(account: str, config: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    if config.get("providerCommand"):
        return _sync_once(account, config, state)
    return _poll_live(account, config, state)


def _text(value: Any, limit: int = MAX_TEXT) -> str:
    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        return ""
    value = str(value).replace("\x00", "").strip()
    return value[:limit]


def _snapshot_items(snapshot: Any) -> list[dict[str, Any]]:
    if isinstance(snapshot, list):
        raw = snapshot
    elif isinstance(snapshot, dict) and isinstance(snapshot.get("items"), list):
        raw = snapshot["items"]
    else:
        raise ValueError("snapshot must be an object with an items array or an items array")
    if len(raw) > MAX_ITEMS:
        raise ValueError(f"snapshot contains too many items (maximum {MAX_ITEMS})")
    return [item for item in raw if isinstance(item, dict)]


def _count(value: Any) -> int:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return max(0, min(9999, int(value)))
        except (OverflowError, ValueError):
            pass
    return 0


def _triage(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    result: dict[str, Any] = {}
    if isinstance(value.get("needsHuman"), bool):
        result["needsHuman"] = value["needsHuman"]
    for key in ("category", "reason"):
        text = _text(value.get(key), 120)
        if text:
            result[key] = text
    return result or None


def _strict_key(value: Any) -> str | None:
    # dsh supplies these as strings. Never truncate or coerce them: two
    # distinct upstream keys must not collapse into one imported conversation.
    if not isinstance(value, str) or value != value.strip() or not value:
        return None
    if len(value) > MAX_KEY or any(ord(char) < 0x20 or ord(char) == 0x7F for char in value):
        return None
    return value


def _stable_key(item: dict[str, Any]) -> tuple[str, str] | None:
    boss = _strict_key(item.get("bossId"))
    job = _strict_key(item.get("jobId"))
    if boss is None or job is None:
        return None
    return boss, job


def _selection_key(pair: tuple[str, str]) -> str:
    return hashlib.sha256((pair[0] + "\x00" + pair[1]).encode()).hexdigest()[:32]


def _normalized_item(item: dict[str, Any], pair: tuple[str, str]) -> dict[str, Any]:
    # This is the one bounded representation used by preview, import, and the
    # snapshot fingerprint. Raw triage and raw platform ids never leave here.
    return {
        "selectionKey": _selection_key(pair),
        "bossName": _text(item.get("bossName"), MAX_NAME),
        "bossTitle": _text(item.get("bossTitle"), MAX_NAME),
        "company": _text(item.get("company"), MAX_NAME),
        "lastMsg": _text(item.get("lastMsg")),
        "lastTime": _text(item.get("lastTime"), 80),
        "unreadCount": _count(item.get("unreadCount")),
        "chatStatus": _text(item.get("chatStatus"), 80),
        "triage": _triage(item.get("triage")),
    }


def _safe_item(item: dict[str, Any]) -> dict[str, Any] | None:
    pair = _stable_key(item)
    return None if pair is None else _normalized_item(item, pair)


def _preview(snapshot: Any) -> dict[str, Any]:
    items = [_safe_item(item) for item in _snapshot_items(snapshot)]
    safe = [item for item in items if item is not None]
    return {
        "source": "user-provided dsh-boss-job snapshot",
        "count": len(safe),
        "skippedWithoutStableConversation": len(items) - len(safe),
        "items": safe,
        "readOnly": True,
        "outboundSupported": False,
    }


def _find_selected(snapshot: Any, selection: Any) -> tuple[dict[str, Any], tuple[str, str]]:
    if not isinstance(selection, dict):
        raise ValueError("select must contain selectionKey")
    wanted = selection.get("selectionKey")
    if not isinstance(wanted, str) or len(wanted) != 32 or any(char not in "0123456789abcdef" for char in wanted):
        raise ValueError("select.selectionKey is required; an index is not a stable conversation id")
    matches = []
    for raw in _snapshot_items(snapshot):
        pair = _stable_key(raw)
        if pair is not None and _selection_key(pair) == wanted:
            matches.append((raw, pair))
    if len(matches) != 1:
        raise ValueError("selected stable conversation is missing or ambiguous")
    return matches[0]


def _peer(account: str, pair: tuple[str, str]) -> str:
    digest = hashlib.sha256((account + "\x00" + pair[0] + "\x00" + pair[1]).encode()).hexdigest()[:24]
    return "snapshot-" + digest


def _event_id(account: str, pair: tuple[str, str], raw: dict[str, Any]) -> str:
    # Fingerprint the same normalized fields that can be shown/imported. This
    # makes meaningful chatStatus/triage changes distinct without hashing raw
    # nested input or allowing hidden fields to affect the identity.
    normalized = _normalized_item(raw, pair)
    body = json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "snapshot-" + hashlib.sha256((account + "\x00" + body).encode()).hexdigest()


def _message(raw: dict[str, Any], pair: tuple[str, str], *, provider_observation: bool = False) -> dict[str, Any]:
    normalized = _normalized_item(raw, pair)
    return {
        "text": ("本地来源观察到的 Boss 直聘会话变化（不是实时来信，也不是用户手动导入）"
                 if provider_observation else "用户导入的 Boss 直聘会话快照（不是实时来信）"),
        "attachment": {
            "snapshot": True,
            "source": "configured local provider observation" if provider_observation else "user-provided dsh-boss-job snapshot",
            **normalized,
            "outboundSupported": False,
        },
    }


def _provider_command(account: str, config: dict[str, Any]) -> list[str]:
    """Return a user-selected local provider command, never a bundled dsh command.

    The provider is an explicit, no-shell executable. It receives a tiny JSON
    request on stdin and must print one inbox JSON object on stdout. Credentials,
    browser profiles, and arbitrary paths are never supplied by this adapter.
    """
    credential = c.read_channel_credential(PDIR, account)
    if credential.get("provider") != "local-json-v1":
        raise ValueError("the account must explicitly authorize provider local-json-v1")
    command = config.get("providerCommand")
    if not isinstance(command, list) or not command or not all(isinstance(x, str) and x for x in command):
        raise ValueError("a local providerCommand list is required; no provider is configured")
    first = command[0]
    name = os.path.basename(first).lower()
    if name in {"dsh", "dsh-boss-job", "boss-job", "boss-job-agent"}:
        raise ValueError("direct dsh-boss-job execution is unsupported; configure a reviewed local provider")
    if not os.path.isabs(first):
        raise ValueError("providerCommand[0] must be an absolute executable path")
    if not os.path.isfile(first) or not os.access(first, os.X_OK):
        raise ValueError("providerCommand[0] is not an executable local file")
    return pc.command_argv(command)


def _provider_snapshot(account: str, config: dict[str, Any]) -> Any:
    command = _provider_command(account, config)
    timeout_ms = config.get("providerTimeoutMs", 10000)
    if isinstance(timeout_ms, bool) or not isinstance(timeout_ms, (int, float)) or not math.isfinite(float(timeout_ms)):
        timeout_ms = 10000
    timeout_s = max(0.1, min(60.0, float(timeout_ms) / 1000.0))
    request = json.dumps({"operation": "inbox", "account": account}, ensure_ascii=False).encode()
    env = {"PATH": os.environ.get("PATH", ""), "LANG": os.environ.get("LANG", "C.UTF-8")}
    for key in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP"):
        if key in os.environ:
            env[key] = os.environ[key]
    env.update(PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
    try:
        proc = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            shell=False,
            env=env,
        )
    except OSError as exc:
        raise RuntimeError(f"local provider could not start: {exc.__class__.__name__}") from exc
    assert proc.stdin is not None and proc.stdout is not None
    try:
        proc.stdin.write(request)
        proc.stdin.close()
        deadline = time.monotonic() + timeout_s
        output: queue.Queue = queue.Queue()

        def read_output() -> None:
            # select() accepts only sockets on Windows; a reader thread also
            # keeps the size bound and timeout for pipes on all three platforms.
            chunks, total = [], 0
            try:
                while total <= MAX_PROVIDER_OUTPUT:
                    chunk = os.read(proc.stdout.fileno(), min(65536, MAX_PROVIDER_OUTPUT + 1 - total))
                    if not chunk:
                        break
                    total += len(chunk)
                    chunks.append(chunk)
                output.put(b"".join(chunks))
            except OSError as exc:
                output.put(exc)

        threading.Thread(target=read_output, daemon=True).start()
        try:
            raw = output.get(timeout=max(0.01, deadline - time.monotonic()))
        except queue.Empty:
            raise RuntimeError("local provider timed out") from None
        if isinstance(raw, OSError):
            raise raw
        if len(raw) > MAX_PROVIDER_OUTPUT:
            raise RuntimeError("local provider output is too large")
        code = proc.wait(timeout=max(0.1, deadline - time.monotonic()))
    except RuntimeError:
        try:
            proc.terminate()
            proc.wait(timeout=1)
        except (OSError, subprocess.TimeoutExpired):
            try:
                proc.kill()
            except OSError:
                pass
        raise
    except (OSError, subprocess.TimeoutExpired) as exc:
        try:
            proc.kill()
        except OSError:
            pass
        raise RuntimeError("local provider timed out") from exc
    finally:
        try:
            proc.stdout.close()
        except OSError:
            pass
    if code != 0:
        raise RuntimeError(f"local provider failed with exit {code}")
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError("local provider did not return JSON inbox data") from exc


def _change_id(account: str, pair: tuple[str, str], raw: dict[str, Any]) -> str | None:
    # Polling is about a new latest message, not unread/triage bookkeeping.
    last_msg = _text(raw.get("lastMsg"))
    last_time = _text(raw.get("lastTime"), 80)
    if not last_msg and not last_time:
        return None
    body = json.dumps({"lastMsg": last_msg, "lastTime": last_time}, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "change-" + hashlib.sha256((account + "\x00" + pair[0] + "\x00" + pair[1] + "\x00" + body).encode()).hexdigest()


def _event_records(account: str, snapshot: Any) -> list[tuple[dict[str, Any], tuple[str, str], str]]:
    records: list[tuple[dict[str, Any], tuple[str, str], str]] = []
    for raw in _snapshot_items(snapshot):
        pair = _stable_key(raw)
        if pair is None:
            continue
        change_id = _change_id(account, pair, raw)
        if change_id is not None:
            records.append((raw, pair, change_id))
    return records


def _sync_account_state(state: dict[str, Any], account: str) -> dict[str, Any]:
    accounts = state.setdefault("syncAccounts", {})
    if not isinstance(accounts, dict):
        accounts = {}
        state["syncAccounts"] = accounts
    item = accounts.setdefault(account, {})
    if not isinstance(item, dict):
        item = {}
        accounts[account] = item
    return item


def _remember(state: dict[str, Any], key: str, outcome: str) -> None:
    seen = state.setdefault("syncSeen", [])
    if not isinstance(seen, list):
        seen = []
        state["syncSeen"] = seen
    seen[:] = [x for x in seen if isinstance(x, dict) and x.get("eventId") != key]
    seen.append({"eventId": key, "outcome": outcome, "at": c.now_ms()})
    del seen[:-1000]


def _mark_sync_paused(state: dict[str, Any], account: str, reason: str) -> None:
    disabled = state.get("syncDisabledAccounts")
    if not isinstance(disabled, dict):
        disabled = {}
        state["syncDisabledAccounts"] = disabled
    disabled.setdefault(account, {"reason": _text(reason, 240) or "provider failed", "at": c.now_ms()})


def _sync_paused(state: dict[str, Any], account: str) -> bool:
    disabled = state.get("syncDisabledAccounts")
    return isinstance(disabled, dict) and account in disabled


def _sync_once(account: str, config: dict[str, Any], state: dict[str, Any], *, baseline: bool | None = None) -> dict[str, Any]:
    # Check under the existing state lock, before contacting the source. An
    # explicit CLI sync must not bypass a pause set by another worker or CLI.
    if _sync_paused(state, account):
        return {"paused": True, "observed": 0, "imported": 0, "unknown": 0, "skipped": 0}
    snapshot = _provider_snapshot(account, config)
    records = _event_records(account, snapshot)
    account_state = _sync_account_state(state, account)
    seen = {x.get("eventId"): x for x in account_state.get("syncSeen", []) if isinstance(x, dict)}
    if baseline is None:
        baseline = not bool(account_state.get("syncInitialized"))
    if baseline:
        for _raw, _pair, event_id in records:
            _remember(account_state, event_id, "baseline")
        account_state["syncInitialized"] = True
        return {"baseline": True, "observed": len(records), "imported": 0, "unknown": 0}
    imported = unknown = skipped = 0
    local_seen = set(seen)
    for raw, pair, event_id in records:
        prior = event_id in local_seen
        if prior:
            skipped += 1
            continue
        if imported + unknown >= MAX_BATCH:
            skipped += 1
            continue
        result = _import({"items": [raw]}, {"selectionKey": _selection_key(pair)}, account, state,
                         provider_observation=True)
        if result.get("outcome") == "confirmed":
            imported += 1
            _remember(account_state, event_id, "confirmed")
        elif result.get("duplicate") is True:
            # An identical snapshot was already confirmed (e.g. by a manual
            # import); no new request was made, so no receipt is missing.
            skipped += 1
            _remember(account_state, event_id, "confirmed")
        else:
            unknown += 1
            _remember(account_state, event_id, "unknown")
            _mark_sync_paused(state, account, "Router receipt unknown; verify the bound Chat before resuming")
            break
        local_seen.add(event_id)
    account_state["syncInitialized"] = True
    result = {"baseline": False, "observed": len(records), "imported": imported, "unknown": unknown, "skipped": skipped}
    if unknown:
        result["paused"] = True
    return result


def _automatic_enabled(account: str, config: dict[str, Any]) -> bool:
    poll = config.get("poll") if isinstance(config.get("poll"), dict) else {}
    if (poll.get("enabled", not bool(config.get("providerCommand"))) is not True
            or config.get("listen") is False):
        return False
    try:
        state = c.load_state(PDIR, SEED)
    except Exception:
        return False
    return not _sync_paused(state, account)


def _disable_automatic(account: str, reason: str) -> None:
    with c.state_lock(PDIR):
        state = c.load_state(PDIR, SEED)
        _mark_sync_paused(state, account, reason)
        c.write_json(c.state_path(PDIR), state)


def _record_poll_failure(account: str, exc: Exception, interval: float) -> float:
    with c.state_lock(PDIR):
        state = c.load_state(PDIR, SEED)
        own = _live_state(state, account)
        failures = own.get("pollFailures") if isinstance(own.get("pollFailures"), dict) else {}
        count = _count(failures.get("count")) + 1
        reason = f"{exc.__class__.__name__}: {exc}"[:240]
        own["pollFailures"] = {"count": count, "reason": reason, "at": c.now_ms()}
        if count >= POLL_FAILURE_LIMIT:
            own["blocked"] = {
                "reason": f"连续 {count} 次轮询失败：{reason}；请检查后执行 verify 或 inbox 恢复",
                "at": c.now_ms(),
            }
            delay = interval
        else:
            delay = min(max(interval, 0.5) * (2 ** count), POLL_BACKOFF_MAX_MS / 1000.0)
        c.write_json(c.state_path(PDIR), state)
        return delay


def listen(account: str, config: dict[str, Any]) -> None:
    poll = config.get("poll") if isinstance(config.get("poll"), dict) else {}
    if not _automatic_enabled(account, config):
        return
    interval_ms = poll.get("intervalMs", DEFAULT_INTERVAL_MS)
    if isinstance(interval_ms, bool) or not isinstance(interval_ms, (int, float)) or not math.isfinite(float(interval_ms)):
        interval_ms = DEFAULT_INTERVAL_MS
    interval = max(0.5, min(86400.0, float(interval_ms) / 1000.0))
    stopped = False
    def stop_listener(signum: int, frame: Any) -> None:
        nonlocal stopped
        stopped = True
    try:
        signal.signal(signal.SIGTERM, stop_listener)
        signal.signal(signal.SIGINT, stop_listener)
    except ValueError:
        pass
    while not stopped:
        delay = interval
        try:
            with c.state_lock(PDIR):
                state = c.load_state(PDIR, SEED)
                result = _poll_once(account, config, state)
                c.write_json(c.state_path(PDIR), state)
            print(json.dumps({"account": account, **result}, ensure_ascii=False), flush=True)
            if result.get("paused") and config.get("providerCommand"):
                break
        except Exception as exc:
            print(f"boss poll failed: {exc.__class__.__name__}: {exc}", file=sys.stderr, flush=True)
            if config.get("providerCommand"):
                try:
                    _disable_automatic(account, f"{exc.__class__.__name__}: {exc}")
                except Exception as state_exc:
                    print(f"boss could not persist disable: {state_exc.__class__.__name__}", file=sys.stderr, flush=True)
                break
            try:
                delay = _record_poll_failure(account, exc, interval)
            except Exception as state_exc:
                print(f"boss could not persist poll failure: {state_exc.__class__.__name__}", file=sys.stderr, flush=True)
                delay = min(max(interval, 0.5) * 2, POLL_BACKOFF_MAX_MS / 1000.0)
        if stopped:
            break
        time.sleep(delay)


def send_job(account: str, config: dict[str, Any], job: dict[str, Any]) -> dict[str, Any]:
    message = dict(job.get("message") or {})
    message.setdefault("target", job.get("peer"))
    if job.get("id"):
        message.setdefault("idempotencyKey", str(job["id"]))
    with c.state_lock(PDIR):
        state = c.load_state(PDIR, SEED)
        return _send_live(account, config, message, state)


def _queue_confirmed(result: Any, account: str, peer: str) -> bool:
    # channel_receive targets a bound Chat; never claim outbound/channel queue.
    if not isinstance(result, dict) or result.get("delivered") != "agent":
        return False
    receipt_id, agent = result.get("id"), result.get("agent")
    return (
        isinstance(receipt_id, str) and bool(receipt_id.strip())
        and isinstance(agent, str) and bool(agent.strip())
        and result.get("chat") == agent
        and result.get("source") == f"channel:{PLUGIN}:{account}:{peer}"
    )


def _import(snapshot: Any, selection: Any, account: str, state: dict[str, Any], *,
            provider_observation: bool = False) -> dict[str, Any]:
    raw, pair = _find_selected(snapshot, selection)
    selection_key = _selection_key(pair)
    event_id = _event_id(account, pair, raw)
    imports = state.setdefault("imports", [])
    if not isinstance(imports, list):
        imports = []
        state["imports"] = imports
    if any(isinstance(item, dict) and item.get("eventId") == event_id for item in imports):
        return {"duplicate": True, "eventId": event_id, "queued": False, "outboundSupported": False}
    peer = _peer(account, pair)
    try:
        result = c.ensure_chat_receive(
            PLUGIN,
            account,
            peer,
            _message(raw, pair, provider_observation=provider_observation),
            delivery="queue",
        )
    except Exception as exc:  # no retry: verify locally before any manual retry
        return {
            "imported": False,
            "queued": False,
            "outcome": "unknown",
            "eventId": event_id,
            "reason": "Router result is unknown; verify locally before retrying",
            "errorType": type(exc).__name__,
            "outboundSupported": False,
        }
    if not _queue_confirmed(result, account, peer):
        return {
            "imported": False,
            "queued": False,
            "outcome": "unknown",
            "eventId": event_id,
            "reason": "Router did not return a positive queue receipt; verify locally before retrying",
            "outboundSupported": False,
        }
    imports.append({"eventId": event_id, "selectionKey": selection_key, "at": c.now_ms()})
    del imports[:-1000]
    return {
        "imported": True,
        "eventId": event_id,
        "queued": True,
        "outcome": "confirmed",
        "delivery": result,
        "outboundSupported": False,
    }


def execute(op: str, args: dict[str, Any], state: dict[str, Any], ctx: c.Ctx) -> Any:
    if op == "preview":
        return _preview(args.get("snapshot"))
    if op == "sync":
        account, config = c.account_of(PLUGIN, args, ctx)
        result = (_sync_once(account, config, state, baseline=args.get("baseline") if isinstance(args.get("baseline"), bool) else None)
                  if config.get("providerCommand") else _poll_live(account, config, state))
        return {"account": account, **result}
    if op == "import":
        snapshot = args.get("snapshot")
        account, _ = c.account_of(PLUGIN, args, ctx)
        return _import(snapshot, args.get("select"), account, state)
    if op == "send":
        account, config = c.account_of(PLUGIN, args, ctx)
        return _send_live(account, config, args, state, getattr(ctx, "turn", None))
    account, config = c.account_of(PLUGIN, args, ctx)
    if op == "resume":
        if args.get("acknowledgeUnknown") is not True:
            raise ValueError("Inspect the actual thread and bound Chat first; acknowledgeUnknown=true is required")
        own = _live_state(state, account)
        pending = own.pop("pendingReceive", {})
        if pending.get("id"):
            own.setdefault("seen", []).append(pending["id"])
        own.pop("pendingSend", None)
        own.pop("blocked", None)
        own.pop("pollFailures", None)
        state.get("syncDisabledAccounts", {}).pop(account, None)
        return {"resumed": True, "retried": False}
    client = client_for(account, config)
    if op == "login-start":
        return client.login_start()
    if op == "login-poll":
        return client.login_poll(args.get("key"))
    if op in ("verify", "whoami"):
        result = client.verify()
        own = _live_state(state, account)
        own.pop("blocked", None)
        own.pop("pollFailures", None)
        return result
    if op == "inbox":
        page = args.get("page", 1)
        if isinstance(page, bool) or not isinstance(page, int) or page < 1:
            raise ValueError("page must be a positive integer")
        result = client.inbox(page)
        own = _live_state(state, account)
        own.pop("blocked", None)
        own.pop("pollFailures", None)
        return {**result, "items": [{**item, "target": _live_peer(_stable_key(item))}
                                   for item in result["items"] if _stable_key(item)]}
    if op == "thread":
        result = client.thread(*_target(args.get("target")))
        for message in result.get("messages", []) if isinstance(result, dict) else []:
            if isinstance(message, dict) and message.get("sender") == "hr":
                sensitive = boss_safety.classify_sensitive(message.get("text"))
                if sensitive:
                    message["sensitiveTopic"] = sensitive
        return result
    if op == "verification-shot":
        return client.verification_shot()
    if op == "verification-click":
        return client.verification_click(args.get("x"), args.get("y"))
    if op == "browser-close":
        return client.close()
    raise ValueError(f"Unknown boss operation: {op}")


def system(_state: dict[str, Any], _data: dict[str, Any], _ctx: c.Ctx) -> str:
    return c.channel_system("multi-freehand plugin boss inbox/thread/send/sync; use inbox target dm:<bossId>:<jobId>, never names or indices; send supports text, idempotencyKey, confirmSensitive; unknown receipts must be checked before resume. Sensitive topics require human handoff; use verification-shot/verification-click for in-browser verification. preview/import remain reference-only snapshots. Read plugins/channel/boss/skills/boss-risk-control/SKILL.md before replying or handling verification. See help for login and delivery rules.")


def main() -> int:
    if sys.argv[1:2] == ["worker"]:
        try:
            return c.worker_entry(PLUGIN, PDIR, listen, send_job,
                                  receive_enabled=lambda config: _automatic_enabled((json.loads(sys.argv[2]) if len(sys.argv) > 2 else {}).get("account", "default"), config))
        except Exception as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
    if sys.argv[1:2] == ["_account"]:
        return c.run_account_hook(PLUGIN, PDIR, lambda account, _config: c.account_profile(
            "Boss直聘", c.read_channel_credential(PDIR, account).get("name") or account))
    operation = sys.argv[1] if len(sys.argv) > 1 else ""
    # Preview is read-only; import alone persists its duplicate guard.
    persist = (lambda _state: None) if operation == "preview" else None
    return c.run_domain(PLUGIN, PDIR, SEED, OPS, execute, system, persist=persist, extra_help="""
  login-start {account?} -> {key,image}; login-poll {account?,key} -> {status}.
  verify / whoami {account?}; browser-close {account?}.
  verification-shot {account?} -> {url,title,text,verification,image}.
  verification-click {account?,x,y} -> click forwarded to the account browser plus screenshot.
  inbox {account?,page?} -> {items:[{target,...}],hasMore}.
  thread {account?,target:"dm:<bossId>:<jobId>"} -> recent visible messages (sensitiveTopic when matched).
  send {account?,target,text,idempotencyKey?,confirmSensitive?} -> standard channel send receipt.
  Sensitive outbound text requires confirmSensitive=true after human handoff; daily send quota and
  4-8s randomized minimum interval are enforced by the plugin.
  sync {account?}: first scan baselines history; poll.replayUnread enables unread replay.
  resume {account?,acknowledgeUnknown:true}: after manual inspection; never retries old effects.
  Poll failures back off exponentially; 3 consecutive failures pause the account until verify/inbox.
  preview {snapshot:{items:[...]}} and import {snapshot,select:{selectionKey}} remain read-only snapshots.
  Inbound rules: delivery.md (Markdown table | peer | sender | mode |) in the bound Chat; example row:
  | dm:<bossId>:<jobId> | <bossId> | queue |.
  Modes: steer/remind/queue/none; default queue. Raw inbound archive (including none):
  states/<chat-id>/messages.jsonl, retained for 24 hours.

  Storage paths (relative to MULTI_FREEHAND_HOME, not the current Chat's working directory):
    plugins/channel/boss/state/config.json: account configuration.
    plugins/channel/boss/state/accounts/<account>.json: provider marker and display name; no browser cookies.
    plugins/channel/boss/state/state.json: poll cursors, deduplication, send receipts and pending outcomes.
    plugins/channel/boss/state/browser/<account>/profile/: private Chrome profile, including login cookies.
    plugins/channel/boss/state/browser/<account>/login.json: temporary QR login session.
    agents/<chat-id>/delivery.md: editable inbound delivery rules.
    states/<chat-id>/messages.jsonl: raw inbound archive.
""")


if __name__ == "__main__":
    raise SystemExit(main())
