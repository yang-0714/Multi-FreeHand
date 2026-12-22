#!/usr/bin/env python3
"""Bilibili channel plugin CLI: message/comment send, incremental poll, and channel worker."""

from __future__ import annotations

import copy
from contextvars import ContextVar
from contextlib import contextmanager
import json
import math
import os
import re
import queue
import signal
import subprocess
import threading
import time
import sys
import urllib.parse
import uuid
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from _shared import common as c  # noqa: E402
from _shared import platform_compat as fcntl
from _shared import delivery  # noqa: E402
from channel.bili.auth import python_command  # noqa: E402

PLUGIN = "bili"
PDIR = Path(__file__).resolve().parent
CLI_HELP = "`multi-freehand plugin bili --help`"
FOLLOWINGS_TTL_MS = 24 * 60 * 60 * 1000
FOLLOWINGS_RETRY_MS = 60 * 60 * 1000
FOLLOWINGS_PAGE_SIZE = 50
FOLLOWINGS_MAX_PAGES = 200
POLL_DEFAULT_TOTAL_TIMEOUT_S = 24.0
POLL_MAX_TOTAL_TIMEOUT_S = 300.0
POLL_HEALTH_MAX_PROGRESS = 256
FOLLOWINGS_REQUEST_TIMEOUT_S = 45.0
OPS = {
    "send": "向给定 UID 发送私信，或向视频/动态/专栏等资源发送评论/回复评论；sent=true/false/unknown，unknown 不自动重试。",
    "poll": "单次增量收信（私信与各资源评论的回复/@ 通知）；首次为历史建立游标，默认不重放旧消息。",
    "receive": "运行期：接收一条 B站私信或评论通知事件（原始负载原样入站）。",
    "listen": "运行期：按配置自行轮询 B站私信与评论回复/@ 通知，并将新事件推送到 Router；独立前台进程。",
    "verify": "测试 B站账号登录状态，返回用户名和 UID。",
    "login-start": "运行期：生成 B站扫码登录二维码。",
    "login-poll": "运行期：查询 B站扫码登录状态并保存凭证。",
}
SEED = c.channel_seed()
_POLL_LOCKED: ContextVar[bool] = ContextVar("bili_poll_locked", default=False)


def credential_path(account: str) -> Path:
    return c.channel_credential_path(PDIR, account)


def credentials(account: str) -> dict[str, Any]:
    return c.read_channel_credential(PDIR, account)


def headers(credential: dict[str, Any]) -> dict[str, str]:
    return {
        "user-agent": "Mozilla/5.0",
        "referer": "https://message.bilibili.com/",
        "origin": "https://message.bilibili.com",
        "cookie": (
            f"SESSDATA={c.need(credential.get('sessdata'), 'SESSDATA')}; "
            f"bili_jct={credential.get('bili_jct') or ''}; "
            f"buvid3={credential.get('buvid3') or ''}; "
            f"DedeUserID={credential.get('dedeuserid') or ''}"
        ),
    }


class PollRequestTimeout(RuntimeError):
    """A single bounded request did not finish; retry GET work on the next tick."""


def _bounded_call(call: Any, timeout: float) -> Any:
    result: queue.Queue = queue.Queue(maxsize=1)

    def worker() -> None:
        try:
            result.put((True, call()))
        except Exception as exc:  # noqa: BLE001
            result.put((False, exc))

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    thread.join(max(0.0, timeout))
    if thread.is_alive():
        raise PollRequestTimeout("Bilibili poll request wall-clock timeout")
    success, value = result.get_nowait()
    if not success:
        raise value
    return value


def api(
    config: dict[str, Any],
    credential: dict[str, Any],
    path: str,
    body: dict[str, Any] | None = None,
    *,
    base: str | None = None,
) -> Any:
    url_base = str(base or config.get("baseURL") or "https://api.vc.bilibili.com").rstrip("/")
    def request() -> Any:
        return c.http_json(
            f"{url_base}{path}",
            method="POST" if body is not None else "GET",
            headers=headers(credential),
            form=body if body is not None else None,
            timeout=float(config.get("_requestTimeoutS", 120.0 if body is None else 30.0)),
        )

    deadline = config.get("_pollDeadline")
    if deadline is not None and body is None:
        timeout = min(float(config.get("_requestTimeoutS", 20)), float(deadline) - time.monotonic() - 1)
        if timeout <= 0:
            raise PollRequestTimeout("Bilibili poll budget exhausted")
        result = _bounded_call(request, timeout)
    else:
        result = request()
    if isinstance(result, dict) and "data" in result:
        return result["data"]
    return result


def _messages(
    config: dict[str, Any],
    credential: dict[str, Any],
    target: Any,
    begin_seqno: Any = None,
    size: Any = None,
) -> Any:
    query = {
        "talker_id": c.need(str(target), "target"),
        "session_type": "1",
        "size": str(size or 50),
        "build": "0",
        "mobi_app": "web",
    }
    if begin_seqno:
        query["begin_seqno"] = str(begin_seqno)
    return api(config, credential, f"/svr_sync/v1/svr_sync/fetch_session_msgs?{urllib.parse.urlencode(query)}")


def _msgfeed(
    config: dict[str, Any],
    credential: dict[str, Any],
    path: str,
    last_id: Any = None,
    last_time: Any = None,
    time_param: str = "reply_time",
) -> Any:
    query = {"build": "0", "mobi_app": "web", "platform": "web"}
    if last_id is not None and last_time is not None:
        query["id"] = str(last_id)
        query[time_param] = str(last_time)
    base = str(config.get("apiURL") or "https://api.bilibili.com")
    return api(config, credential, f"{path}?{urllib.parse.urlencode(query)}", base=base)


def _replies(
    config: dict[str, Any],
    credential: dict[str, Any],
    last_id: Any = None,
    last_time: Any = None,
) -> Any:
    return _msgfeed(config, credential, "/x/msgfeed/reply", last_id, last_time, "reply_time")


def _ats(
    config: dict[str, Any],
    credential: dict[str, Any],
    last_id: Any = None,
    last_time: Any = None,
) -> Any:
    return _msgfeed(config, credential, "/x/msgfeed/at", last_id, last_time, "at_time")


def followings_path(account: str) -> Path | None:
    folder = delivery.chat_folder(PLUGIN, account, state=True)
    return None if folder is None else folder / "followings.json"


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _following_ids(value: Any) -> list[str] | None:
    if not isinstance(value, list):
        return None
    ids: list[str] = []
    seen: set[str] = set()
    for item in value:
        if isinstance(item, bool) or not isinstance(item, (str, int)):
            return None
        text = str(item)
        if not text.isdigit() or int(text) <= 0:
            return None
        if text not in seen:
            seen.add(text)
            ids.append(text)
    return ids


def _load_followings_cache(path: Path, account: str, uid: str) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if data.get("account") != account or str(data.get("uid") or "") != uid:
        return None
    ids = _following_ids(data.get("ids"))
    fetched = data.get("fetchedAt", 0)
    attempted = data.get("attemptedAt", 0)
    if ids is None or not _is_int(fetched) or fetched < 0 or not _is_int(attempted) or attempted < 0:
        return None
    refresh = data.get("refresh")
    return {
        "version": 1,
        "account": account,
        "uid": uid,
        "ids": ids,
        "fetchedAt": fetched,
        "attemptedAt": attempted,
        "refresh": refresh if isinstance(refresh, dict) else None,
    }


def _save_followings_cache(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{uuid.uuid4().hex}.tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.replace(tmp, path)
        path.chmod(0o600)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _followings_fresh(cache: dict[str, Any], now: int) -> bool:
    fetched = cache.get("fetchedAt")
    return _is_int(fetched) and 0 < fetched <= now and now - fetched < FOLLOWINGS_TTL_MS


def _followings_refresh_throttled(cache: dict[str, Any] | None, now: int) -> bool:
    if cache is None:
        return False
    attempted = cache.get("attemptedAt")
    return _is_int(attempted) and 0 < attempted <= now and now - attempted < FOLLOWINGS_RETRY_MS


def _resume_refresh(cache: dict[str, Any], uid: str, now: int) -> dict[str, Any] | None:
    refresh = cache.get("refresh") if cache else None
    if not isinstance(refresh, dict) or str(refresh.get("uid") or "") != uid:
        return None
    started = refresh.get("startedAt")
    page = refresh.get("pn")
    ids = _following_ids(refresh.get("ids"))
    if (
        not _is_int(started)
        or not _is_int(page)
        or page < 1
        or ids is None
        or started > now
        or now - started >= FOLLOWINGS_TTL_MS
    ):
        return None
    return {"startedAt": started, "pn": page, "ids": ids}


@contextmanager
def _followings_lock(path: Path):
    lock_path = path.with_name(".followings.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    acquired = False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except BlockingIOError:
            pass
        yield acquired
    finally:
        if acquired:
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _followings_timeout(config: dict[str, Any]) -> float:
    try:
        timeout = float(config.get("_requestTimeoutS") or FOLLOWINGS_REQUEST_TIMEOUT_S)
    except (TypeError, ValueError):
        timeout = FOLLOWINGS_REQUEST_TIMEOUT_S
    return min(FOLLOWINGS_REQUEST_TIMEOUT_S, max(1.0, timeout))


def _fetch_followings_page(
    config: dict[str, Any],
    credential: dict[str, Any],
    uid: str,
    page: int,
) -> dict[str, Any]:
    base = str(config.get("apiURL") or "https://api.bilibili.com").rstrip("/")
    query = urllib.parse.urlencode({
        "vmid": uid,
        "pn": str(page),
        "ps": str(FOLLOWINGS_PAGE_SIZE),
        "order": "desc",
        "order_type": "",
    })
    request_headers = {**headers(credential), "referer": f"https://space.bilibili.com/{uid}/relation/follow"}
    payload = c.http_json(
        f"{base}/x/relation/followings?{query}",
        headers=request_headers,
        timeout=_followings_timeout(config),
    )
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        raise ValueError("Bilibili followings response is missing data")
    return data


def _refresh_followings(
    path: Path,
    account: str,
    config: dict[str, Any],
    credential: dict[str, Any],
    uid: str,
    cache: dict[str, Any] | None,
    now: int,
    *,
    deadline: float | None = None,
) -> set[str]:
    old_ids = list(cache["ids"]) if cache else []
    fetched_at = cache["fetchedAt"] if cache else 0
    attempted_at = cache["attemptedAt"] if cache else 0
    partial = _resume_refresh(cache, uid, now) if cache else None
    if partial:
        ids = list(partial["ids"])
        page = partial["pn"]
        started = partial["startedAt"]
    else:
        ids = []
        page = 1
        started = now
    seen = set(ids)
    total: int | None = None
    refresh_record: dict[str, Any] | None = None
    timeout = _followings_timeout(config)
    try:
        while True:
            if deadline is not None and deadline - time.monotonic() < timeout + 1:
                return set(old_ids)
            data = _bounded_call(
                lambda: _fetch_followings_page(config, credential, uid, page),
                timeout,
            )
            items = data.get("list")
            if items is None:
                items = []
            if not isinstance(items, list):
                raise ValueError("Bilibili followings list is invalid")
            added = 0
            for item in items:
                if not isinstance(item, dict):
                    continue
                mid = item.get("mid")
                if isinstance(mid, bool) or not isinstance(mid, (str, int)):
                    continue
                text = str(mid)
                if not text.isdigit() or int(text) <= 0 or text in seen:
                    continue
                seen.add(text)
                ids.append(text)
                added += 1
            raw_total = data.get("total")
            if _is_int(raw_total) and raw_total >= 0:
                total = raw_total
            elif isinstance(raw_total, str) and raw_total.isdigit():
                total = int(raw_total)
            if not items:
                done = True
            elif total is not None:
                done = len(seen) >= total
            else:
                done = len(items) < FOLLOWINGS_PAGE_SIZE
            if done:
                _save_followings_cache(path, {
                    "version": 1,
                    "account": account,
                    "uid": uid,
                    "fetchedAt": now,
                    "attemptedAt": now,
                    "ids": ids,
                })
                return set(ids)
            if added == 0:
                raise ValueError("Bilibili followings pagination returned no new entries")
            page += 1
            if page > FOLLOWINGS_MAX_PAGES:
                raise ValueError("Bilibili followings list exceeds pagination limit")
            refresh_record = {
                "uid": uid,
                "startedAt": started,
                "pn": page,
                "ids": list(ids),
                "total": total,
            }
            _save_followings_cache(path, {
                "version": 1,
                "account": account,
                "uid": uid,
                "fetchedAt": fetched_at,
                "attemptedAt": attempted_at,
                "ids": old_ids,
                "refresh": refresh_record,
            })
    except Exception as exc:  # noqa: BLE001
        failed: dict[str, Any] = {
            "version": 1,
            "account": account,
            "uid": uid,
            "fetchedAt": fetched_at,
            "attemptedAt": now,
            "ids": old_ids,
        }
        if refresh_record is not None:
            failed["refresh"] = refresh_record
        elif partial is not None:
            failed["refresh"] = {
                "uid": uid,
                "startedAt": started,
                "pn": page,
                "ids": list(ids),
                "total": total,
            }
        _save_followings_cache(path, failed)
        print(f"bili followings refresh failed: {exc}", file=sys.stderr, flush=True)
        return set(old_ids)


def _followings_ids(
    account: str,
    config: dict[str, Any],
    credential: dict[str, Any],
    now: int,
    *,
    deadline: float | None = None,
) -> set[str]:
    uid = str(credential.get("dedeuserid") or "").strip()
    if not uid.isdigit():
        return set()
    path = followings_path(account)
    if path is None:
        return set()
    cache = _load_followings_cache(path, account, uid)
    current = set(cache["ids"]) if cache else set()
    if cache is not None and _followings_fresh(cache, now):
        return current
    if _followings_refresh_throttled(cache, now):
        return current
    with _followings_lock(path) as acquired:
        if not acquired:
            return current
        cache = _load_followings_cache(path, account, uid)
        current = set(cache["ids"]) if cache else set()
        if cache is not None and _followings_fresh(cache, now):
            return current
        if _followings_refresh_throttled(cache, now):
            return current
        return _refresh_followings(
            path, account, config, credential, uid, cache, now, deadline=deadline,
        )


COMMENT_TARGET_RE = re.compile(r"^(?:\d+|av\d+|BV[0-9A-Za-z]{10})$")
COMMENT_KINDS = {
    4: "activity",
    6: "black_room",
    11: "dynamic_draw",
    12: "article",
    14: "audio",
    17: "dynamic",
    19: "audio_list",
    22: "manga",
    33: "cheese",
}
COMMENT_KIND_TYPES = {name: code for code, name in COMMENT_KINDS.items()}


def _parse_comment_type(part: str) -> int | None:
    if part in COMMENT_KIND_TYPES:
        return COMMENT_KIND_TYPES[part]
    if part.startswith("type") and part[4:].isdigit() and int(part[4:]) > 0:
        return int(part[4:])
    return None


def _parse_comment_target(target: str) -> dict[str, Any]:
    parts = target.split(":")
    if len(parts) < 2 or parts[0] != "comment" or any(not part for part in parts):
        raise ValueError("comment target must be comment:<video>[:<root>[:<parent>]] or comment:<kind>:<id>[:<root>[:<parent>]]")
    type_id = _parse_comment_type(parts[1])
    if type_id is not None:
        if len(parts) not in (3, 4, 5):
            raise ValueError("comment target must be comment:<kind>:<id>[:<root>[:<parent>]]")
        resource = parts[2]
        if not resource.isdigit() or int(resource) <= 0:
            raise ValueError("comment target ID must be a positive integer")
        rest = parts[3:]
    else:
        if len(parts) not in (2, 3, 4):
            raise ValueError("comment target must be comment:<video>[:<root>[:<parent>]] or comment:<kind>:<id>[:<root>[:<parent>]]")
        type_id = 1
        resource = parts[1]
        if not COMMENT_TARGET_RE.fullmatch(resource):
            raise ValueError("comment target video must be a BVID, av ID, or aid")
        rest = parts[2:]
    root = parent = None
    if len(rest) >= 1:
        if not re.fullmatch(r"\d+", rest[0]) or int(rest[0]) <= 0:
            raise ValueError("comment target root must be a comment ID")
        root = int(rest[0])
    if len(rest) == 2:
        if not re.fullmatch(r"\d+", rest[1]) or int(rest[1]) <= 0:
            raise ValueError("comment target parent must be a comment ID")
        parent = int(rest[1])
    return {"type": type_id, "resource": resource, "root": root, "parent": parent}


def _reply_id(row: dict[str, Any]) -> int:
    value = str(row.get("id") or "")
    if not re.fullmatch(r"\d+", value):
        raise ValueError("reply notification is missing id")
    return int(value)


def _comment_business_id(item: dict[str, Any]) -> int:
    value = item.get("business_id")
    if value in (None, ""):
        return 1
    text = str(value)
    if not text.isdigit() or int(text) <= 0:
        raise ValueError("comment notification has invalid business_id")
    return int(text)


def _reply_peer(row: dict[str, Any]) -> str:
    item = row.get("item")
    if not isinstance(item, dict):
        raise ValueError("reply notification is missing item")
    business = _comment_business_id(item)
    oid = str(item.get("subject_id") or "")
    source = str(item.get("source_id") or "")
    root = str(item.get("root_id") or "")
    if not root.isdigit() or int(root) == 0:
        root = source
    parent = source or root
    if not all(re.fullmatch(r"\d+", value) and int(value) > 0 for value in (oid, root, parent)):
        raise ValueError("reply notification is missing comment identifiers")
    if business == 1:
        prefix = f"comment:{oid}"
    else:
        prefix = f"comment:{COMMENT_KINDS.get(business, f'type{business}')}:{oid}"
    peer = f"{prefix}:{root}"
    return peer if parent == root else f"{peer}:{parent}"


def _send_comment(
    account: str,
    config: dict[str, Any],
    target: dict[str, Any],
    text: str,
) -> dict[str, Any]:
    script = Path(__file__).resolve().with_name("native.py")
    python = _python_command(config)
    payload: dict[str, Any] = {"type": target["type"], "resource": target["resource"], "text": text}
    if target.get("root") is not None:
        payload["root"] = target["root"]
    if target.get("parent") is not None:
        payload["parent"] = target["parent"]
    env = dict(os.environ)
    env["BILI_CREDENTIAL_FILE"] = str(credential_path(account))
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(PDIR) + (os.pathsep + existing if existing else "")
    try:
        proc = subprocess.run(
            [python, str(script), "comment"],
            input=json.dumps(payload, ensure_ascii=False),
            env=env,
            capture_output=True,
            text=True, encoding="utf-8",
            timeout=60,
        )
    except subprocess.TimeoutExpired:
        raise c.HttpError("Bilibili comment send timed out; delivery is unknown", rejected=False) from None
    except OSError as exc:
        raise c.HttpError(f"Bilibili comment sender is unavailable: {exc}", rejected=False) from None
    detail = (proc.stderr or proc.stdout).strip()
    if proc.returncode == 3:
        raise c.HttpError(detail or "Bilibili rejected the comment", rejected=True)
    if proc.returncode != 0:
        raise c.HttpError(detail or f"Bilibili comment sender exited {proc.returncode}", rejected=False)
    try:
        result = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError:
        raise c.HttpError("Bilibili comment sender returned invalid JSON", rejected=False) from None
    if not isinstance(result, dict):
        raise c.HttpError("Bilibili comment sender returned no receipt", rejected=False)
    return result


def _send(
    account: str,
    config: dict[str, Any],
    value: dict[str, Any],
    state: dict[str, Any],
    turn: str | None,
) -> dict[str, Any]:
    value = {**value, "target": c.channel_target(value)}
    target = c.need(str(value.get("target") or ""), "target")
    if target.startswith("comment:"):
        provided = c.content_fields(value, ("text", "image"))
        if "image" in provided:
            raise ValueError("Bilibili comment send supports text only")
        text = c.need(value.get("text"), "text")
        parsed = _parse_comment_target(target)
        credential = credentials(account)
        c.need(credential.get("sessdata"), "SESSDATA")
        c.need(credential.get("bili_jct"), "bili_jct")
        return c.send_receipt(
            PLUGIN,
            account,
            value,
            state,
            lambda: _send_comment(account, config, parsed, text),
            turn=turn,
        )
    if not re.fullmatch(r"\d+", target):
        raise ValueError("target must be a Bilibili UID or comment target")
    provided = c.content_fields(value, ("text", "image"))
    credential = credentials(account)
    c.need(credential.get("bili_jct"), "bili_jct")
    sender_uid = c.need(str(credential.get("dedeuserid") or ""), "dedeuserid")
    parts: list[dict[str, Any]] = []
    for kind in provided:
        if kind == "text":
            msg_type = "1"
            content = json.dumps(
                {"content": c.need(value.get("text"), "text")},
                ensure_ascii=False,
                separators=(",", ":"),
            )
        else:
            image = value.get("image")
            if isinstance(image, str):
                image_payload: dict[str, Any] = {"url": c.need(image, "image")}
            elif isinstance(image, dict):
                image_payload = {"url": c.need(image.get("url"), "image.url")}
                for key in ("height", "width", "imageType", "original", "size"):
                    if image.get(key) is not None:
                        image_payload[key] = image[key]
            else:
                raise ValueError("image must be a URL string or an object with url")
            for key in ("height", "width", "imageType", "original", "size"):
                if value.get(key) is not None:
                    image_payload[key] = value[key]
            msg_type = "2"
            content = json.dumps(image_payload, ensure_ascii=False, separators=(",", ":"))
        form = {
            "msg[sender_uid]": sender_uid,
            "msg[receiver_id]": target,
            "msg[receiver_type]": "1",
            "msg[msg_type]": msg_type,
            "msg[msg_status]": "0",
            "msg[content]": content,
            "msg[timestamp]": str(int(c.now_ms() / 1000)),
            "msg[new_face_version]": "0",
            "msg[dev_id]": uuid.uuid4().hex,
            "from_firework": "0",
            "build": "0",
            "mobi_app": "web",
            "csrf_token": credential["bili_jct"],
            "csrf": credential["bili_jct"],
        }
        receipt = c.send_receipt(
            PLUGIN,
            account,
            value,
            state,
            lambda form=form: api(config, credential, "/web_im/v1/web_im/send_msg", form),
            turn=turn,
        )
        parts.append(receipt)
        if c.receipt_status(receipt)[0] != "ok":
            break
    return c.aggregate_receipts(parts, len(provided))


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
    if owns_state:
        state = c.load_state(PDIR, SEED)
    receipt = _send(account, config, value, state, turn)
    if owns_state:
        _save_bili_state(state, owner="domain")
    return receipt


def send_job(account: str, config: dict[str, Any], job: dict[str, Any]) -> dict[str, Any]:
    return send(account, config, job.get("peer"), job.get("message") or {})


def receive_raw(args: dict[str, Any], state: dict[str, Any], account: str, config: dict[str, Any]) -> Any:
    raw = args.get("event") if isinstance(args.get("event"), dict) else args
    event_id = raw.get("id") or raw.get("msg_key")
    target = raw.get("target") or raw.get("talker_id")
    if not target and isinstance(raw.get("item"), dict):
        target = _reply_peer(raw)
    if not event_id or not target:
        raise ValueError("event id and target are required")
    sender_value = raw.get("sender") or raw.get("sender_uid")
    if sender_value is None and isinstance(raw.get("user"), dict):
        sender_value = raw["user"].get("mid")
    sender = "" if sender_value in (None, "") else str(sender_value)
    scope = raw.get("scope") or ("comment" if str(target).startswith("comment:") else "user")
    followed = _followings_ids(account, config, credentials(account), c.now_ms())
    meta = {
        "id": str(event_id),
        "target": str(target),
        "sender": sender,
        "scope": scope,
    }
    return delivery.receive(
        PLUGIN,
        account,
        meta,
        raw,
        state,
        lambda: "remind" if sender and sender in followed else "queue",
    )


QR_HEADERS = {"user-agent": "Mozilla/5.0", "referer": "https://www.bilibili.com/"}


def _passport_url(config: dict[str, Any]) -> str:
    return str(config.get("passportURL") or "https://passport.bilibili.com").rstrip("/")


def _python_command(config: dict[str, Any]) -> str:
    return python_command(config, os.environ)


def _qr_image(config: dict[str, Any], url: str) -> str:
    script = Path(__file__).resolve().with_name("native.py")
    python = _python_command(config)
    try:
        proc = subprocess.run(
            [python, str(script), "qr", url],
            env=dict(os.environ),
            capture_output=True,
            text=True, encoding="utf-8",
            timeout=30,
        )
    except OSError as exc:
        raise RuntimeError(f"Bilibili QR image generator is unavailable: {exc}") from None
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise RuntimeError(detail or f"Bilibili QR image generator exited {proc.returncode}")
    image = proc.stdout.strip()
    if not image.startswith("data:image/"):
        raise RuntimeError("Bilibili QR image generator returned no image")
    return image


def _query_value(url: Any, name: str) -> str:
    text = str(url or "")
    query = text.split("?", 1)[1] if "?" in text else ""
    for part in query.split("&"):
        if "=" not in part:
            continue
        key, value = part.split("=", 1)
        if key.lower() == name.lower():
            return value
    return ""


def verify(account: str, config: dict[str, Any]) -> dict[str, Any]:
    credential = credentials(account)
    c.need(credential.get("sessdata"), "SESSDATA")
    url = str(config.get("navURL") or "https://api.bilibili.com/x/web-interface/nav")
    try:
        payload = c.http_json(url, headers=headers(credential), timeout=25)
    except c.HttpError as exc:
        raise RuntimeError(f"Bilibili verify failed: {exc}") from None
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict) or not data.get("isLogin"):
        raise ValueError("Bilibili credential is not logged in")
    return {
        "ok": True,
        "account": account,
        "uid": str(data.get("mid") or ""),
        "uname": data.get("uname") or "",
    }


def login_start(account: str, config: dict[str, Any]) -> dict[str, Any]:
    payload = c.http_json(
        f"{_passport_url(config)}/x/passport-login/web/qrcode/generate?source=main-fe-header",
        headers=QR_HEADERS,
        timeout=25,
    )
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        raise RuntimeError("Bilibili QR login did not return QR data")
    url = c.need(data.get("url"), "Bilibili QR login URL")
    key = c.need(data.get("qrcode_key"), "Bilibili QR login key")
    return {"key": key, "url": url, "image": _qr_image(config, url)}


def login_poll(account: str, config: dict[str, Any], key: Any) -> dict[str, Any]:
    qrcode_key = c.need(key, "key")
    payload = c.http_json(
        f"{_passport_url(config)}/x/passport-login/web/qrcode/poll?{urllib.parse.urlencode({'qrcode_key': qrcode_key})}",
        headers=QR_HEADERS,
        timeout=25,
    )
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        raise RuntimeError("Bilibili QR login poll returned no data")
    status = data.get("code")
    if status == 86101:
        return {"status": "pending"}
    if status == 86090:
        return {"status": "scanned"}
    if status == 86038:
        return {"status": "expired"}
    if status != 0:
        raise ValueError(f"Bilibili QR login failed: {data.get('message') or status}")
    credential = {
        "sessdata": _query_value(data.get("url"), "SESSDATA"),
        "bili_jct": _query_value(data.get("url"), "bili_jct"),
        "ac_time_value": str(data.get("refresh_token") or ""),
        "buvid3": "",
        "buvid4": "",
        "dedeuserid": _query_value(data.get("url"), "DedeUserID"),
        "saved_at": time.time(),
    }
    if not credential["sessdata"] or not credential["dedeuserid"]:
        raise ValueError("Bilibili QR login response is missing credentials")
    c.write_channel_credential(PDIR, account, credential)
    return {"status": "done", "uid": credential["dedeuserid"]}


def _poll_total_timeout(config: dict[str, Any]) -> float:
    poll = config.get("poll") if isinstance(config.get("poll"), dict) else {}
    value = poll.get("totalTimeoutS", POLL_DEFAULT_TOTAL_TIMEOUT_S)
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return POLL_DEFAULT_TOTAL_TIMEOUT_S
    if parsed <= 0 or not math.isfinite(parsed):
        return POLL_DEFAULT_TOTAL_TIMEOUT_S
    return min(parsed, POLL_MAX_TOTAL_TIMEOUT_S)


def _receive_poll_event(account: str, event_id: str, peer: str, row: dict[str, Any], state: dict[str, Any], *, sender: str, scope: str, delivery_mode: str, deadline: float | None = None) -> Any:
    remaining = None if deadline is None else deadline - time.monotonic()
    if remaining is not None and remaining <= 0:
        raise PollRequestTimeout("Bilibili poll budget exhausted before inbound delivery")
    call = lambda: c.receive_raw_event(PLUGIN, account, event_id, peer, row, state, sender=sender, scope=scope, delivery=delivery_mode)
    return call() if remaining is None else _bounded_call(call, remaining)


def execute(op: str, args: dict[str, Any], state: dict[str, Any], ctx: c.Ctx) -> Any:
    account, config = c.account_of(PLUGIN, args, ctx)
    if op == "verify":
        return verify(account, config)
    if op == "login-start":
        return login_start(account, config)
    if op == "login-poll":
        return login_poll(account, config, args.get("key"))
    if op == "receive":
        return receive_raw(args, state, account, config) or {"ignored": True}
    if op == "listen":
        listen(account, config)
        return ""
    if op == "send":
        return send(account, config, None, args, state=state, turn=ctx.turn)
    if op == "poll":
        received: list[Any] = []
        deadline = time.monotonic() + _poll_total_timeout(config)
        with _poll_owner(account):
            _poll_account(
                account, config, c.load_state(PDIR, SEED), c.now_ms(),
                deadline=deadline, received=received, locked=True,
            )
        return {"received": received, "initialized": True}
    raise ValueError(f"Unknown bili operation: {op}")


def system(state: dict[str, Any], data: dict[str, Any], _ctx: c.Ctx) -> str:
    return c.channel_system(CLI_HELP)


def account_profile(account: str, config: dict[str, Any]) -> dict[str, Any]:
    credential = credentials(account)
    c.need(credential.get("sessdata"), "SESSDATA")
    payload = c.http_json(
        str(config.get("navURL") or "https://api.bilibili.com/x/web-interface/nav"),
        headers=headers(credential),
        timeout=25,
    )
    data = payload.get("data") if isinstance(payload, dict) else None
    name = data.get("uname") if isinstance(data, dict) else None
    return c.account_profile("Bilibili", name)


HELP_EXTRA = """Operation details:
  Common:
    Arguments are one JSON object (pass "-" to read it from stdin). Output is JSON on stdout; errors go to stderr
    with exit 1. account? defaults to the current Chat's account on bili, otherwise "default".

  send
    Send a private message to a Bilibili UID, or post a comment/comment reply on a video or other comment resource.
    args:
      target   string (required) - one of: a Bilibili UID (<uid> or "channel:bili:<account>:<uid>"),
               "comment:<video>" for a new top-level video comment, "comment:<video>:<root>" to reply to root
               comment <root>, or "comment:<video>:<root>:<parent>" to reply to sub-comment <parent> under
               <root>. <video> is a BVID (BV...), av ID (av123), or numeric aid.
               Non-video comment resources use "comment:<kind>:<id>" to post directly, or
               "comment:<kind>:<id>:<root>[:<parent>]" to reply. <kind> is one of dynamic, dynamic_draw,
               article, audio, audio_list, activity, black_room, manga, cheese, or type<business_id>; <id> is the
               positive numeric resource ID (e.g. opus/dynamic ID, cvid, auid).
      text?    string - message or comment text; required for comment targets, optional with image for private
               messages.
      image?   string | object - private messages only: Bilibili image-hosted URL, or {"url": "...", "width"?,
               "height"?, "imageType"?, "original"?, "size"?}; text and image may be combined.
      account? string - account name.
    returns receipt JSON:
      {"account", "target", "text", "turn", "at", "sent": true|false|"unknown", "messageId"?, "result"?, "error"?};
      combining text and image also returns "messageIds" and "parts".
      sent=false or "unknown" means failed/unconfirmed; it is not retried automatically. The CLI still exits 0
      for a receipt, so always inspect sent.
    example: multi-freehand plugin bili send '{"target":"123456","text":"hello"}'
    example: multi-freehand plugin bili send '{"target":"comment:BV1...:123456:234567","text":"hello"}'
    example: multi-freehand plugin bili send '{"target":"comment:dynamic:123456789:123456","text":"hello"}'

  poll
    Run one incremental poll for private messages and comment reply/@ notifications across video and other
    comment resources (/x/msgfeed/reply and /x/msgfeed/at), persisting cursors in plugins/channel/bili/state/state.json.
    args: {"account?": "..."}.
    The first poll only initializes cursors unless account config poll.replayUnread is true; later polls deliver
    messages, replies, and @ mentions newer than the stored cursors. Inbound video comment notification events use
    peer "comment:<video>:<root>[:<parent>]"; non-video resources use "comment:<kind>:<id>:<root>[:<parent>]",
    so replying through the message tool is symmetric with receiving. Delivery mode follows the bound Chat's
    delivery.md rules first; without a rule, senders followed by this account default to remind and everyone
    else to queue.
    returns: {"received": [...], "initialized": true}; pollHealth.<account> in state.json records the last
    phase/reason/time for diagnostics only and never clears an uncertain inbound marker.
    example: multi-freehand plugin bili poll '{}'

  receive
    Runtime operation: deliver one raw Bilibili private-message or comment-notification event unchanged to the bound Chat.
    Delivery mode follows delivery.md rules first, then defaults by whether the sender is followed by this account.
    args: account? string; event? object (or top-level fields) with "id" or "msg_key", and "target" or
      "talker_id" (or comment notification item identifiers); optional sender/sender_uid and scope.
    returns runtime channel_receive response, {"duplicate": true, "id": "..."}, or {"ignored": true} when dropped.

  listen
    Foreground listener: polls the configured account on poll.intervalMs for private messages and comment
    reply/@ notifications across video and other comment resources, persists incremental state, and pushes each
    new raw event to the Router through channel_receive. Stops on SIGTERM.
    args: {"account?": "..."}.

  verify
    Test the current account's saved login against the account info API.
    args: {"account?": "..."}. returns {"ok": true, "account", "uid", "uname"}.

  login-start / login-poll
    Runtime operations for QR login: generate a QR image, then poll the login key until it is pending, scanned,
    expired, or done. On success the account credential is saved to plugins/channel/bili/state/accounts/<account>.json.
    args: {"account?": "..."} for login-start; {"account?": "...", "key": "<qrcode_key>"} for login-poll.

Channel actions:
  Full Bilibili capabilities come from two external tools. The Web QR login credentials in
  plugins/channel/bili/state/accounts/<account>.json authorize both; no separate `bili login` is required.
  - `bili` (bilibili-cli): run `bili --help` / `bili <command> --help` for videos, users, dynamics, search,
    favorites, history, watch-later, rankings, hot, like/coin/triple, etc. The `bili` shim resolves the current
    Chat account's sandbox credential automatically. Read video comments with `bili video <BV or URL> --comments --json`.
  - `bilibili_api` (bilibili-api-python): run Python with `bili-python <args...>` (configured account python)
    and call `from bili_auth import credential` to construct the current account Credential. This exposes SDK
    capabilities not covered by this plugin CLI or bili CLI, such as reading/deleting/liking comments, danmaku,
    user relations, uploads, creator center, live, etc. The plugin's own send posts comments and comment
    replies (video, dynamic, article, audio, etc.) through this same account credential.
    example: bili-python -c 'import asyncio; from bili_auth import credential; from bilibili_api import user; print(asyncio.run(user.get_self_info(credential())).get("name"))'
    comment example:
      bili-python - <<'PY'
      import asyncio
      from bili_auth import credential
      from bilibili_api import comment
      from bilibili_api.utils.aid_bvid_transformer import bvid2aid
      asyncio.run(comment.send_comment(text="hello", oid=bvid2aid("BV1..."), type_=comment.CommentResourceType.VIDEO, credential=credential()))
      PY
  The plugin itself implements private-message and comment/comment reply send, private-message, comment reply,
  and @ notification polling, QR login, and account verify. The message tool targets
  channel:bili:<account>[:<peer>]. UID peers accept any combination of {"text": "..."} and
  {"image": "<Bilibili image URL>"} (optionally with width/height), sent in that order through the
  private-message API. Video and other comment peers accept {"text": "..."} and post or reply through
  bilibili_api. Links can be sent in text.
  A channel target has no expect map; timeout_s waits for any inbound reply from the same peer.

Configuration:
  plugins/channel/bili/state/config.json accounts.<account>: {title, baseURL, apiURL, passportURL, navURL, cli, python, poll: {enabled,
    intervalMs, replayUnread, requestTimeoutS}}.
  Credentials live in plugins/channel/bili/state/accounts/<account>.json with keys sessdata, bili_jct, ac_time_value, buvid3,
  buvid4, dedeuserid, saved_at. The account `python` interpreter must provide the qrcode and bilibili_api
  modules; `bili-python` runs that interpreter with a per-account credential sandbox. `cli` (default `bili`)
  is the external bilibili-cli command.

Runtime-only operations: system, worker (not agent commands).

Inbound message delivery:
  Edit delivery.md (a Markdown table) in the bound Chat's agent folder (beside AGENT.md). Table columns:
  | peer | sender | mode |. Keys: peer -> sender UID; peer is the DM UID or the symmetric comment:<...>
  address shown as the inbound message source.
  Example row: | comment:123:50 | 431369758 | queue |
  A sender rule takes priority: steer (inject at the next step), remind (queue with a pending-message reminder),
  queue (queue quietly), none (drop without waking).
  Without a rule: sender followed by this account -> remind; everyone else -> queue.
  The account following list is mirrored locally at states/<chat-id>/followings.json inside the bound Chat's
  state folder and refreshed at most once per day (failed refreshes keep the previous copy and retry after one hour).
  Without a bound Chat, unconfigured senders default to queue and the list is not refreshed. Changes apply to the next
  message; remove a row to restore defaults. An empty table means no overrides.

Inbound message archive:
  Every raw inbound message (including delivery=none) is appended as one JSON line to
  states/<chat-id>/messages.jsonl inside the bound Chat's state folder. Each line has
  at, account, id, peer, sender, scope, delivery and raw. Records older than 24 hours are discarded
  when the archive is next written."""


def _merge_records(latest: Any, candidate: Any, *, inbox: bool) -> list[dict[str, Any]]:
    merged = []
    seen = set()
    for rows in (latest, candidate):
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict):
                continue
            if inbox:
                key = (str(row.get("account")), str(row.get("id")))
            elif row.get("messageId") is not None:
                key = (str(row.get("account")), "messageId", str(row["messageId"]))
            else:
                # No ID is issued for false/unknown sends. Deduplicate an exact saved
                # receipt, not just the same peer/text (intentional repeats are valid).
                key = ("receipt", json.dumps(row, sort_keys=True, ensure_ascii=False, default=str))
            if key not in seen:
                seen.add(key)
                merged.append(copy.deepcopy(row))
    return merged


def _merge_bili_state(latest: dict[str, Any], candidate: dict[str, Any], *,
                      owner: str, account: str | None = None) -> dict[str, Any]:
    merged = copy.deepcopy(latest)
    for key, value in candidate.items():
        if key not in merged:
            merged[key] = copy.deepcopy(value)
    merged["inbox"] = _merge_records(latest.get("inbox"), candidate.get("inbox"), inbox=True)
    merged["outbox"] = _merge_records(latest.get("outbox"), candidate.get("outbox"), inbox=False)
    cursors = copy.deepcopy(latest.get("cursors") or {})
    for key, value in (candidate.get("cursors") or {}).items():
        before = cursors.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            cursors[key] = max(before, value) if isinstance(before, int) and not isinstance(before, bool) else value
        elif key not in cursors:
            cursors[key] = copy.deepcopy(value)
    merged["cursors"] = cursors
    conversations = copy.deepcopy(latest.get("conversations") or {})
    for key, value in (candidate.get("conversations") or {}).items():
        previous = conversations.get(key)
        if not isinstance(value, dict):
            continue
        if not isinstance(previous, dict) or int(value.get("lastAt") or 0) > int(previous.get("lastAt") or 0):
            conversations[key] = copy.deepcopy(value)
    merged["conversations"] = conversations
    for field in ("pollProgress", "pollInFlight", "pollHealth"):
        # Domain send/receive never own these fields: stale snapshots cannot resurrect
        # a completed page or cleared uncertain marker. Poll owns only its account.
        owned = copy.deepcopy(latest.get(field) or {})
        if owner == "poll" and account is not None:
            current = candidate.get(field) or {}
            if account in current:
                owned[account] = copy.deepcopy(current[account])
            else:
                owned.pop(account, None)
        if field in latest or field in candidate or owned:
            merged[field] = owned
    return merged


def _save_bili_state_locked(state: dict[str, Any], *, owner: str, account: str | None = None) -> None:
    """Merge and replace state; the caller must already hold c.state_lock(PDIR)."""
    path = c.state_path(PDIR)
    path.parent.mkdir(parents=True, exist_ok=True)
    latest = c.load_state(PDIR, SEED)
    merged = _merge_bili_state(latest, state, owner=owner, account=account)
    c.write_json(path, merged)
    path.chmod(0o600)


def _save_bili_state(state: dict[str, Any], *, owner: str, account: str | None = None) -> None:
    """The shared lock covers only read/merge/replace, never platform or runtime requests."""
    with c.state_lock(PDIR):
        _save_bili_state_locked(state, owner=owner, account=account)


def _save_poll_state(state: dict[str, Any], account: str, *, locked: bool | None = None) -> None:
    if locked is None:
        locked = _POLL_LOCKED.get()
    saver = _save_bili_state_locked if locked else _save_bili_state
    saver(state, owner="poll", account=account)


def _mark_poll_health(
    state: dict[str, Any],
    account: str,
    phase: str,
    reason: str,
    *,
    incomplete: bool = False,
    save: bool = True,
) -> None:
    """Persist bounded poll progress for diagnostics without changing recovery decisions."""
    health = state.setdefault("pollHealth", {})
    previous = health.get(account) if isinstance(health.get(account), dict) else {}
    try:
        count = max(0, int(previous.get("progressCount") or 0)) + 1
    except (TypeError, ValueError):
        count = 1
    count = min(POLL_HEALTH_MAX_PROGRESS, count)
    health[account] = {
        "phase": phase,
        "reason": reason,
        "lastProgressAt": c.now_ms(),
        "progressCount": count,
        "incomplete": bool(incomplete),
    }
    if save:
        _save_poll_state(state, account, locked=_POLL_LOCKED.get())


@contextmanager
def _poll_owner(account: str):
    if not c.ACCOUNT_RE.fullmatch(account):
        raise ValueError("Invalid account identifier")
    path = c.state_path(PDIR).with_name(f"poll-{account}.lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError(f"poll already running for {account}") from None
        yield

def _seq(row: dict[str, Any]) -> int:
    try:
        return int(row.get("msg_seqno") or 0)
    except (TypeError, ValueError):
        return 0


def _delivery_mode(account: str, peer: str, sender: str, followed: set[str]) -> str:
    rule = delivery.sender_rule(PLUGIN, account, peer, sender or None)
    if rule is not None:
        return rule
    return "remind" if sender and sender in followed else "queue"


def _poll_account(account: str, config: dict[str, Any], state: dict[str, Any],
                  now: int, deadline: float | None = None, *, received: list[Any] | None = None,
                  locked: bool = False) -> bool:
    token = _POLL_LOCKED.set(bool(locked))
    try:
        return _poll_account_impl(account, config, state, now, deadline, received=received, locked=locked)
    finally:
        _POLL_LOCKED.reset(token)


def _poll_account_impl(account: str, config: dict[str, Any], state: dict[str, Any],
                       now: int, deadline: float | None = None, *, received: list[Any] | None = None,
                       locked: bool = False) -> bool:
    """Checkpoint GET/page work across restarts and every acknowledged inbound event."""
    if state.get("pollInFlight", {}).get(account):
        _mark_poll_health(state, account, "held", "inflight-unconfirmed", incomplete=True)
        raise RuntimeError("prior inbound outcome is unconfirmed; held to avoid duplicate delivery")
    poll = config.get("poll") or {}
    request_timeout = min(22.0, max(1.0, float(poll.get("requestTimeoutS", 20))))
    bounded_config = (
        {**config, "_pollDeadline": deadline, "_requestTimeoutS": request_timeout}
        if deadline is not None
        else config
    )
    credential = credentials(account)
    followed = _followings_ids(account, bounded_config, credential, now, deadline=deadline)
    if deadline is not None and deadline <= time.monotonic():
        _mark_poll_health(state, account, "followings", "deadline-after-followings", incomplete=True)
        return False
    _mark_poll_health(state, account, "sessions", "followings-ready")
    progress = state.setdefault("pollProgress", {})
    cursors = state.setdefault("cursors", {})
    work = progress.get(account)
    if not isinstance(work, dict):
        sessions = api(bounded_config, credential,
                       "/session_svr/v1/session_svr/get_sessions?session_type=1&group_id=0&build=0&mobi_app=web")
        pending = []
        for session in (sessions.get("session_list") or []) if isinstance(sessions, dict) else []:
            peer = str(session.get("talker_id") or "")
            if not peer.isdigit():
                continue
            key = f"{account}:{peer}"
            before = cursors.get(key)
            last = session.get("last_msg")
            latest = _seq(last) if isinstance(last, dict) and last.get("msg_seqno") is not None else None
            # A known latest seq is enough for a new-history baseline, no message fetch needed.
            if before is None and latest is not None and not poll.get("replayUnread"):
                cursors[key] = latest
                continue
            if latest is not None and before is not None and latest <= int(before):
                continue
            pending.append({"peer": peer, "before": before,
                            "unread": bool(session.get("unread_count")), "rows": [], "ready": False})
        work = {"pending": pending}
        progress[account] = work
        _mark_poll_health(state, account, "sessions", "sessions-fetched")
    else:
        _mark_poll_health(state, account, "sessions", "checkpoint-resumed")
    pending = work["pending"]
    while pending:
        item = pending[0]
        peer = item["peer"]
        key = f"{account}:{peer}"
        before = item.get("before")
        if not item.get("ready"):
            # A sessions GET and a messages GET can each take 12-20 seconds. Never start
            # the next full request without room; saved descriptors make the next tick useful.
            if deadline is not None and deadline - time.monotonic() < request_timeout + 1:
                _mark_poll_health(state, account, "messages", f"deadline-before-request:{peer}", incomplete=True)
                return False
            _mark_poll_health(state, account, "messages", f"messages-request:{peer}")
            batch = _messages(bounded_config, credential, peer, item.get("begin"))
            rows = list(batch.get("messages") or []) if isinstance(batch, dict) else []
            if item.get("begin"):
                rows = [row for row in rows if _seq(row) < int(item["begin"])]
            merged = {_seq(row): row for row in item.get("rows", [])}
            merged.update({_seq(row): row for row in rows if _seq(row) > int(before or 0)})
            item["rows"] = sorted(merged.values(), key=_seq)
            oldest = min((_seq(row) for row in rows), default=0)
            more = (before is not None and rows and isinstance(batch, dict)
                    and batch.get("has_more") and oldest > int(before))
            item["ready"] = not bool(more)
            if more:
                item["begin"] = oldest
            _mark_poll_health(state, account, "messages", f"messages-page:{peer}")
            if more:
                # Rotate sessions so one long history does not starve the others.
                pending.append(pending.pop(0))
                _save_poll_state(state, account, locked=locked)
                continue
        while item["rows"]:
            if deadline is not None and deadline - time.monotonic() < 2.5:
                _mark_poll_health(state, account, "messages", "deadline-before-event", incomplete=True)
                return False
            row = item["rows"][0]
            seq = _seq(row)
            current = int(cursors.get(key) or 0)
            sender_value = row.get("sender_uid")
            sender = "" if sender_value in (None, "") else str(sender_value)
            should_receive = (seq > current and (before is not None or poll.get("replayUnread"))
                              and (before is not None or item.get("unread"))
                              and sender != str(credential.get("dedeuserid")))
            if should_receive:
                event_id = str(row.get("msg_key") or f"{peer}:{seq}")
                mode = _delivery_mode(account, peer, sender, followed)
                meta = {"id": event_id, "target": peer, "sender": sender, "scope": "user"}
                archived = delivery.archive(PLUGIN, account, meta, row, mode)
                if mode != "none":
                    # Persist an intent before local RPC. A crash/timeout leaves a held marker,
                    # not an automatic replay of a message the runtime may already have accepted.
                    state.setdefault("pollInFlight", {})[account] = {
                        "peer": peer, "id": event_id, "seqno": seq}
                    _save_poll_state(state, account, locked=locked)
                    _mark_poll_health(state, account, "messages", f"event-delivery:{event_id}")
                    result = _receive_poll_event(
                        account, event_id, peer, row, state,
                        sender=sender, scope="user", delivery_mode=mode, deadline=deadline,
                    )
                    if archived is None:
                        delivery.archive(PLUGIN, account, meta, row, mode)
                    if received is not None:
                        received.append(result)
                    state["pollInFlight"].pop(account, None)
            cursors[key] = max(current, seq)
            item["rows"].pop(0)
            # Do not lose successful delivery when a later event/session fails.
            _save_poll_state(state, account, locked=locked)
        pending.pop(0)
        _save_poll_state(state, account, locked=locked)
    feeds = (
        {"name": "replies", "key": f"{account}:replies", "fetch": _replies, "time": "reply_time"},
        {"name": "at", "key": f"{account}:at", "fetch": _ats, "time": "at_time"},
    )
    for feed in feeds:
        feed_work = work.get(feed["name"])
        feed_key = feed["key"]
        time_key = feed["time"]
        if not isinstance(feed_work, dict):
            feed_work = {
                "fresh": feed_key not in cursors,
                "baseline": feed_key not in cursors and not poll.get("replayUnread"),
                "rows": [],
                "ready": False,
                "next": None,
            }
            work[feed["name"]] = feed_work
            _save_poll_state(state, account, locked=locked)
        while not feed_work.get("ready"):
            if deadline is not None and deadline - time.monotonic() < request_timeout + 1:
                _mark_poll_health(state, account, feed["name"], "deadline-before-request", incomplete=True)
                return False
            page = feed_work.get("next") if isinstance(feed_work.get("next"), dict) else {}
            _mark_poll_health(state, account, feed["name"], f'{feed["name"]}-request')
            batch = feed["fetch"](bounded_config, credential, page.get("id"), page.get("time"))
            raw_rows = list(batch.get("items") or []) if isinstance(batch, dict) else []
            stored = cursors.get(feed_key)
            stored_int = int(stored) if isinstance(stored, int) and not isinstance(stored, bool) else None
            merged = {
                str(row.get("id")): row
                for row in feed_work.get("rows", [])
                if isinstance(row, dict) and row.get("id") is not None
            }
            valid_rows: list[tuple[int, dict[str, Any]]] = []
            for row in raw_rows:
                if not isinstance(row, dict):
                    continue
                try:
                    rid = _reply_id(row)
                except ValueError:
                    continue
                valid_rows.append((rid, row))
                if feed_work.get("baseline") or (stored_int is not None and rid <= stored_int):
                    continue
                merged[str(row.get("id"))] = row
            feed_work["rows"] = sorted(
                merged.values(),
                key=lambda row: (int(row.get(time_key) or 0), _reply_id(row)),
            )
            if feed_work.get("baseline"):
                baseline_id = max((rid for rid, _row in valid_rows), default=0)
                cursors[feed_key] = max(stored_int or 0, baseline_id)
            cursor_info = batch.get("cursor") if isinstance(batch, dict) and isinstance(batch.get("cursor"), dict) else None
            oldest = min((rid for rid, _row in valid_rows), default=0)
            more = bool(
                not feed_work.get("fresh")
                and not feed_work.get("baseline")
                and valid_rows
                and cursor_info
                and not cursor_info.get("is_end")
                and oldest > int(stored or 0)
                and cursor_info.get("id")
                and cursor_info.get("time") is not None
            )
            feed_work["ready"] = not more
            feed_work["next"] = {"id": cursor_info.get("id"), "time": cursor_info.get("time")} if more else None
            _mark_poll_health(state, account, feed["name"], f'{feed["name"]}-page')
        while feed_work.get("rows"):
            if deadline is not None and deadline - time.monotonic() < 2.5:
                _mark_poll_health(state, account, feed["name"], "deadline-before-event", incomplete=True)
                return False
            row = feed_work["rows"][0]
            rid = _reply_id(row)
            current = int(cursors.get(feed_key) or 0)
            sender_info = row.get("user") if isinstance(row.get("user"), dict) else {}
            sender_value = sender_info.get("mid")
            sender = "" if sender_value in (None, "") else str(sender_value)
            peer = None
            if rid > current and sender != str(credential.get("dedeuserid")):
                try:
                    peer = _reply_peer(row)
                except ValueError:
                    peer = None
            if peer is not None:
                event_id = str(rid)
                mode = _delivery_mode(account, peer, sender, followed)
                meta = {"id": event_id, "target": peer, "sender": sender, "scope": "comment"}
                archived = delivery.archive(PLUGIN, account, meta, row, mode)
                if mode != "none":
                    state.setdefault("pollInFlight", {})[account] = {
                        "peer": peer, "id": event_id, "seqno": rid}
                    _save_poll_state(state, account, locked=locked)
                    _mark_poll_health(state, account, "comments", f"event-delivery:{event_id}")
                    result = _receive_poll_event(
                        account, event_id, peer, row, state,
                        sender=sender, scope="comment", delivery_mode=mode, deadline=deadline,
                    )
                    if archived is None:
                        delivery.archive(PLUGIN, account, meta, row, mode)
                    if received is not None:
                        received.append(result)
                    state["pollInFlight"].pop(account, None)
            cursors[feed_key] = max(current, rid)
            feed_work["rows"].pop(0)
            _save_poll_state(state, account, locked=locked)
    _mark_poll_health(state, account, "complete", "poll-complete", incomplete=False)
    for feed in feeds:
        work.pop(feed["name"], None)
    progress.pop(account, None)
    cursors[f"{account}:lastPoll"] = now
    _save_poll_state(state, account, locked=locked)
    return True


def _spawn_poll_child(account: str) -> subprocess.Popen[Any]:
    return subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), "_poll_once", account],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=None,
        env=dict(os.environ),
    )


def _terminate_poll_child(child: subprocess.Popen[Any]) -> None:
    if child.poll() is not None:
        return
    child.terminate()
    try:
        child.wait(timeout=2)
    except subprocess.TimeoutExpired:
        child.kill()
        try:
            child.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass


def _poll_inflight_held(account: str) -> bool:
    state = c.load_state(PDIR, SEED)
    inflight = state.get("pollInFlight")
    return isinstance(inflight, dict) and bool(inflight.get(account))


def _clear_poll_inflight(account: str) -> None:
    with _poll_owner(account):
        state = c.load_state(PDIR, SEED)
        inflight = state.get("pollInFlight")
        if isinstance(inflight, dict) and account in inflight:
            inflight.pop(account, None)
            _save_poll_state(state, account)


class _PollSupervisor:
    def __init__(self, account: str) -> None:
        self.account = account
        self.child: subprocess.Popen[Any] | None = None
        self.skipped = False

    def tick(self) -> str:
        child = self.child
        if child is not None and child.poll() is None:
            if not self.skipped:
                self.skipped = True
                return "skipped"
            _terminate_poll_child(child)
            print("bili poll still running after one skipped tick; killed and relaunching", file=sys.stderr, flush=True)
            if _poll_inflight_held(self.account):
                self.child = None
                self.skipped = False
                print("bili poll child stopped with an unconfirmed inbound event; holding for reconciliation", file=sys.stderr, flush=True)
                return "held"
            self.child = _spawn_poll_child(self.account)
            self.skipped = False
            return "restarted"
        if child is not None:
            child.poll()
            self.child = None
        if _poll_inflight_held(self.account):
            self.skipped = False
            return "held"
        self.child = _spawn_poll_child(self.account)
        self.skipped = False
        return "started"

    def stop(self) -> None:
        if self.child is not None:
            _terminate_poll_child(self.child)
            self.child = None


def run_poll_once(account: str) -> int:
    try:
        ctx = c.Ctx(PLUGIN, PDIR)
        accounts = ctx.config.get("accounts") if isinstance(ctx.config.get("accounts"), dict) else {}
        config = accounts.get(account)
        if not isinstance(config, dict):
            return 0
        poll = config.get("poll") if isinstance(config.get("poll"), dict) else {}
        if not poll.get("enabled"):
            return 0
        deadline = time.monotonic() + _poll_total_timeout(config)
        with _poll_owner(account):
            state = c.load_state(PDIR, SEED)
            complete = _poll_account(account, config, state, c.now_ms(), deadline=deadline)
        print(json.dumps({"complete": complete}), flush=True)
        return 0
    except Exception as exc:  # noqa: BLE001
        print(f"error: {exc}", file=sys.stderr, flush=True)
        return 1


def listen(account: str, config: dict[str, Any]) -> None:
    """Supervise a poll child every interval; skip one overlap, then kill and relaunch."""
    stop = threading.Event()

    def stop_listener(signum: int, frame: Any) -> None:
        stop.set()

    signal.signal(signal.SIGTERM, stop_listener)
    signal.signal(signal.SIGINT, stop_listener)
    poll = config.get("poll") if isinstance(config.get("poll"), dict) else {}
    if not poll.get("enabled"):
        return
    interval = max(0.001, float(poll.get("intervalMs", 30000)) / 1000.0)
    supervisor = _PollSupervisor(account)
    next_tick = time.monotonic()
    try:
        while not stop.is_set():
            delay = next_tick - time.monotonic()
            if delay > 0 and stop.wait(delay):
                break
            try:
                supervisor.tick()
            except Exception as exc:  # noqa: BLE001
                print(f"error: {exc}", file=sys.stderr, flush=True)
            next_tick = time.monotonic() + interval
    finally:
        supervisor.stop()


def main() -> int:
    if sys.argv[1:2] == ["_poll_once"]:
        return run_poll_once(sys.argv[2] if len(sys.argv) > 2 else "")
    if sys.argv[1:2] == ["worker"]:
        try:
            return c.worker_entry(
                PLUGIN,
                PDIR,
                listen,
                send_job,
                receive_enabled=lambda config: bool((config.get("poll") or {}).get("enabled")),
            )
        except Exception as exc:  # noqa: BLE001
            print(f"error: {exc}", file=sys.stderr)
            return 1
    if sys.argv[1:2] == ["_account"]:
        return c.run_account_hook(PLUGIN, PDIR, account_profile)
    return c.run_domain(
        PLUGIN, PDIR, SEED, OPS, execute, system, extra_help=HELP_EXTRA,
        persist=lambda state: _save_bili_state_locked(state, owner="domain"),
    )


if __name__ == "__main__":
    raise SystemExit(main())
