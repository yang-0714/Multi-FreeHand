#!/usr/bin/env python3
"""Bilibili channel plugin runtime: message/comment send, incremental poll, and channel worker."""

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
from channel.bili import device as device_mod  # noqa: E402
from channel.bili.auth import python_command  # noqa: E402

PLUGIN = "bili"
PDIR = Path(__file__).resolve().parent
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
RUNTIME_OPS = {key: value for key, value in OPS.items() if key in {"login-start", "login-poll", "receive", "listen", "poll", "verify"}}
SEED = c.channel_seed()
_POLL_LOCKED: ContextVar[bool] = ContextVar("bili_poll_locked", default=False)
COMMENT_MIN_GAP_MS = 10 * 1000
COMMENT_RISK_CODES = {-352, -412, -509, 12015}
COMMENT_RISK_PAUSE_MS = 30 * 60 * 1000
COMMENT_HIDDEN_PAUSE_MS = 2 * 60 * 60 * 1000
COMMENT_VERIFY_ATTEMPTS = 3
COMMENT_VERIFY_DELAY_S = 1.0
COMMENT_ERROR_HINTS = {
    -101: "login expired; scan the QR code again",
    -111: "csrf mismatch; scan the QR code again",
    -352: "blocked by Bilibili risk control",
    -412: "request rate limited by Bilibili",
    -509: "request rate limited by Bilibili",
    12002: "the comment section is closed",
    12015: "Bilibili requires verification (risk control)",
    12051: "duplicate comment",
}
WEB_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
)


class BiliSendError(c.HttpError):
    def __init__(self, message: str, *, rejected: bool = False, code: int | None = None) -> None:
        super().__init__(message, rejected=rejected)
        self.code = code


def credential_path(account: str) -> Path:
    return c.channel_credential_path(PDIR, account)


def device_path(account: str) -> Path:
    return credential_path(account).with_suffix(".device.json")


def credentials(account: str) -> dict[str, Any]:
    value = dict(c.read_channel_credential(PDIR, account))
    device = device_mod.load(device_path(account))
    for key in ("buvid3", "buvid4", "b_nut", "_uuid", "bili_ticket"):
        if device.get(key) and not value.get(key):
            value[key] = device[key]
    return value


def headers(credential: dict[str, Any]) -> dict[str, str]:
    cookies = [
        f"SESSDATA={c.need(credential.get('sessdata'), 'SESSDATA')}",
        f"bili_jct={credential.get('bili_jct') or ''}",
        f"buvid3={credential.get('buvid3') or ''}",
    ]
    for key in ("buvid4", "b_nut", "_uuid", "bili_ticket"):
        if credential.get(key):
            cookies.append(f"{key}={credential[key]}")
    cookies.append(f"DedeUserID={credential.get('dedeuserid') or ''}")
    return {
        "user-agent": "Mozilla/5.0",
        "referer": "https://message.bilibili.com/",
        "origin": "https://message.bilibili.com",
        "cookie": "; ".join(cookies),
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


def _parse_native_error(detail: str) -> tuple[str, int | None]:
    try:
        payload = json.loads(detail)
    except json.JSONDecodeError:
        return detail, None
    if not isinstance(payload, dict):
        return detail, None
    error = payload.get("error")
    code = payload.get("code")
    return (
        str(error) if error else detail,
        code if isinstance(code, int) and not isinstance(code, bool) else None,
    )


def _comment_level(config: dict[str, Any], credential: dict[str, Any]) -> int | None:
    url = str(config.get("navURL") or "https://api.bilibili.com/x/web-interface/nav")
    try:
        payload = c.http_json(url, headers=headers(credential), timeout=15)
    except Exception:  # noqa: BLE001
        return None
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        return None
    if data.get("isLogin") is False:
        raise BiliSendError("Bilibili credential is not logged in; scan the QR code again", rejected=True)
    level_info = data.get("level_info") if isinstance(data.get("level_info"), dict) else {}
    level = level_info.get("current_level", data.get("level"))
    if isinstance(level, int) and not isinstance(level, bool):
        return level
    try:
        return int(level)
    except (TypeError, ValueError):
        return None


def _comment_state(
    config: dict[str, Any],
    credential: dict[str, Any],
    oid: int,
    type_id: int,
    rpid: str,
    root: Any,
) -> int | None:
    base = str(config.get("apiURL") or "https://api.bilibili.com").rstrip("/")
    request_headers = {
        **headers(credential),
        "user-agent": WEB_UA,
        "referer": "https://www.bilibili.com",
        "origin": "https://www.bilibili.com",
    }
    is_root = root is None or str(root) == "0" or str(root) == str(rpid)
    for page in ((1,) if is_root else (1, 2, 3)):
        query = urllib.parse.urlencode({
            "type": str(type_id),
            "oid": str(oid),
            "root": str(rpid) if is_root else str(root),
            "ps": "20",
            "pn": str(page),
        })
        try:
            payload = c.http_json(f"{base}/x/v2/reply/detail?{query}", headers=request_headers, timeout=8)
        except Exception:  # noqa: BLE001
            return None
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            return None
        root_row = data.get("root") if isinstance(data.get("root"), dict) else None
        if is_root:
            if isinstance(root_row, dict) and root_row.get("state") is not None:
                try:
                    return int(root_row["state"])
                except (TypeError, ValueError):
                    return None
            return None
        rows: list[Any] = []
        if isinstance(root_row, dict):
            rows.extend(root_row.get("replies") or [])
        rows.extend(data.get("replies") or [])
        for row in rows:
            if isinstance(row, dict) and str(row.get("rpid")) == str(rpid):
                try:
                    return int(row["state"]) if row.get("state") is not None else None
                except (TypeError, ValueError):
                    return None
        if not (data.get("replies") or []):
            break
    return None


def _verify_comment_visibility(
    config: dict[str, Any],
    credential: dict[str, Any],
    oid: int,
    type_id: int,
    rpid: str,
    root: Any,
) -> int | None:
    try:
        delay = max(0.0, float(os.environ.get("BILI_VERIFY_DELAY_S", str(COMMENT_VERIFY_DELAY_S))))
    except ValueError:
        delay = COMMENT_VERIFY_DELAY_S
    state: int | None = None
    for attempt in range(COMMENT_VERIFY_ATTEMPTS):
        if attempt:
            time.sleep(delay * attempt)
        observed = _comment_state(config, credential, oid, type_id, rpid, root)
        if observed is not None:
            state = observed
        if observed == 0:
            return 0
    return state


def _comment_guard(state: dict[str, Any], account: str) -> dict[str, Any]:
    guards = state.get("writeGuards")
    if not isinstance(guards, dict):
        return {}
    guard = guards.get(account)
    return guard if isinstance(guard, dict) else {}


def _set_comment_guard(state: dict[str, Any], account: str, **values: Any) -> dict[str, Any]:
    guards = state.setdefault("writeGuards", {})
    if not isinstance(guards, dict):
        guards = {}
        state["writeGuards"] = guards
    guard = guards.get(account)
    if not isinstance(guard, dict):
        guard = {}
        guards[account] = guard
    guard.update(values)
    return guard


def _check_comment_guard(state: dict[str, Any], account: str, now: int) -> None:
    guard = _comment_guard(state, account)
    until = guard.get("pauseUntil")
    if isinstance(until, int) and not isinstance(until, bool) and until > now:
        wait = max(1, math.ceil((until - now) / 1000))
        reason = guard.get("pauseReason") or "Bilibili risk control"
        raise BiliSendError(f"Bilibili comment writes are paused for {wait}s: {reason}", rejected=True)
    last = guard.get("lastCommentAt")
    if isinstance(last, int) and not isinstance(last, bool) and now - last < COMMENT_MIN_GAP_MS:
        wait = max(1, math.ceil((COMMENT_MIN_GAP_MS - (now - last)) / 1000))
        raise BiliSendError(f"Bilibili comment rate limit: wait {wait}s before sending another comment", rejected=True)


def _record_comment_write(
    state: dict[str, Any],
    account: str,
    now: int,
    *,
    pause_ms: int = 0,
    reason: str = "",
) -> None:
    guard = _comment_guard(state, account)
    last = guard.get("lastCommentAt")
    values: dict[str, Any] = {
        "lastCommentAt": max(last if isinstance(last, int) and not isinstance(last, bool) else 0, now),
    }
    if pause_ms:
        until = now + pause_ms
        previous = guard.get("pauseUntil")
        if not isinstance(previous, int) or isinstance(previous, bool) or previous < until:
            values["pauseUntil"] = until
            values["pauseReason"] = reason
    _set_comment_guard(state, account, **values)


def _send_comment(
    account: str,
    config: dict[str, Any],
    target: dict[str, Any],
    text: str,
) -> dict[str, Any]:
    credential = credentials(account)
    if _comment_level(config, credential) == 0:
        raise BiliSendError(
            "Bilibili account level is 0; level 0 accounts cannot post comments. "
            "Complete Bilibili's level test first.",
            rejected=True,
        )
    script = Path(__file__).resolve().with_name("native.py")
    python = _python_command(config)
    payload: dict[str, Any] = {"type": target["type"], "resource": target["resource"], "text": text}
    if target.get("root") is not None:
        payload["root"] = target["root"]
    if target.get("parent") is not None:
        payload["parent"] = target["parent"]
    env = dict(os.environ)
    env["BILI_CREDENTIAL_FILE"] = str(credential_path(account))
    env["BILI_DEVICE_FILE"] = str(device_path(account))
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
    error, code = _parse_native_error(detail)
    if proc.returncode == 3:
        raise BiliSendError(error or "Bilibili rejected the comment", rejected=True, code=code)
    if proc.returncode != 0:
        raise BiliSendError(error or f"Bilibili comment sender exited {proc.returncode}", rejected=False, code=code)
    try:
        result = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError:
        raise c.HttpError("Bilibili comment sender returned invalid JSON", rejected=False) from None
    if not isinstance(result, dict):
        raise c.HttpError("Bilibili comment sender returned no receipt", rejected=False)
    rpid = result.get("messageId") or result.get("rpid") or result.get("rpid_str")
    oid = result.get("oid")
    type_id = result.get("type", target.get("type"))
    if rpid is not None and oid is not None and str(rpid).isdigit() and isinstance(type_id, int):
        credential = credentials(account)
        state = _verify_comment_visibility(config, credential, int(oid), type_id, str(rpid), target.get("root"))
        result["state"] = state
        result["visibility"] = "public" if state == 0 else ("hidden" if state is not None else "unknown")
    else:
        result["visibility"] = "unknown"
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

        def send_comment() -> dict[str, Any]:
            now = c.now_ms()
            _check_comment_guard(state, account, now)
            try:
                result = _send_comment(account, config, parsed, text)
            except BiliSendError as exc:
                if exc.code in COMMENT_RISK_CODES:
                    _record_comment_write(
                        state, account, now,
                        pause_ms=COMMENT_RISK_PAUSE_MS,
                        reason="Bilibili risk control rejected the last comment",
                    )
                    hint = COMMENT_ERROR_HINTS.get(exc.code)
                    message = f"{hint}: {exc}" if hint else str(exc)
                    raise BiliSendError(
                        f"{message} (comment writes paused for 30 minutes)",
                        rejected=True,
                        code=exc.code,
                    ) from None
                raise
            if result.get("visibility") == "hidden":
                _record_comment_write(
                    state, account, now,
                    pause_ms=COMMENT_HIDDEN_PAUSE_MS,
                    reason="Bilibili set the last comment to self-only",
                )
            else:
                _record_comment_write(state, account, now)
            return result

        receipt = c.send_receipt(PLUGIN, account, value, state, send_comment, turn=turn)
        result = receipt.get("result") if isinstance(receipt.get("result"), dict) else {}
        visibility = result.get("visibility")
        if visibility == "hidden":
            state_value = result.get("state")
            receipt["sent"] = "unknown"
            receipt["visibility"] = "hidden"
            receipt["state"] = state_value
            receipt["error"] = (
                f"Bilibili accepted the comment but set it to self-only (state={state_value}); "
                "it is not publicly visible. Comment writes are paused for 2 hours."
            )
            guard = _comment_guard(state, account)
            if isinstance(guard.get("pauseUntil"), int):
                receipt["pausedUntil"] = guard["pauseUntil"]
        elif visibility in ("public", "unknown"):
            receipt["visibility"] = visibility
            if result.get("state") is not None:
                receipt["state"] = result.get("state")
        code = receipt.get("code")
        if isinstance(code, int) and not isinstance(code, bool) and code in COMMENT_RISK_CODES:
            hint = COMMENT_ERROR_HINTS.get(code)
            if hint and hint not in str(receipt.get("error") or ""):
                receipt["error"] = f"{hint}: {receipt.get('error') or ''}".strip()
            guard = _comment_guard(state, account)
            if isinstance(guard.get("pauseUntil"), int):
                receipt["pausedUntil"] = guard["pauseUntil"]
        return receipt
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


def _content_text(value: Any) -> str:
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return ""
        if text.startswith("{"):
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError:
                return text
            if isinstance(parsed, dict):
                for key in ("content", "text", "message"):
                    inner = parsed.get(key)
                    if isinstance(inner, str) and inner.strip():
                        return inner.strip()
                return ""
        return text
    if isinstance(value, dict):
        for key in ("content", "text", "message"):
            inner = value.get(key)
            if isinstance(inner, str) and inner.strip():
                return inner.strip()
    return ""


def message_content_text(raw: Any) -> str:
    if not isinstance(raw, dict):
        return ""
    for key in ("source_content", "content", "text", "message"):
        text = _content_text(raw.get(key))
        if text:
            return text
    item = raw.get("item") if isinstance(raw.get("item"), dict) else None
    if item is not None:
        for key in ("source_content", "content", "text"):
            text = _content_text(item.get(key))
            if text:
                return text
    return ""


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
        description=message_content_text(raw),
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
    description = message_content_text(row)
    extra = {"description": description} if description else {}
    call = lambda: c.receive_raw_event(
        PLUGIN, account, event_id, peer, row, state,
        sender=sender, scope=scope, delivery=delivery_mode, **extra,
    )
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
    return ""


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
    guards = copy.deepcopy(latest.get("writeGuards") or {})
    if not isinstance(guards, dict):
        guards = {}
    candidate_guards = candidate.get("writeGuards")
    if not isinstance(candidate_guards, dict):
        candidate_guards = {}
    for key, value in candidate_guards.items():
        if not isinstance(value, dict):
            continue
        previous = guards.get(key) if isinstance(guards.get(key), dict) else {}
        merged_guard = copy.deepcopy(previous)
        for field in ("lastCommentAt", "pauseUntil"):
            old = previous.get(field)
            new = value.get(field)
            old_int = old if isinstance(old, int) and not isinstance(old, bool) else 0
            new_int = new if isinstance(new, int) and not isinstance(new, bool) else 0
            if new_int > old_int:
                merged_guard[field] = new_int
        old_pause = previous.get("pauseUntil")
        new_pause = value.get("pauseUntil")
        if (
            isinstance(new_pause, int)
            and not isinstance(new_pause, bool)
            and new_pause > (old_pause if isinstance(old_pause, int) and not isinstance(old_pause, bool) else 0)
        ):
            merged_guard["pauseReason"] = str(value.get("pauseReason") or "")
        elif "pauseReason" in previous:
            merged_guard["pauseReason"] = previous["pauseReason"]
        guards[key] = merged_guard
    if guards or "writeGuards" in latest or "writeGuards" in candidate:
        merged["writeGuards"] = guards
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


def run_agent_operation(op: str) -> int:
    return c.run_operation(
        PLUGIN, PDIR, SEED, op, execute,
        persist=lambda state: _save_bili_state_locked(state, owner="domain"),
    )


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
    if sys.argv[1:2] in (["--help"], ["-h"], ["help"]):
        print(c.runtime_help_text(PLUGIN, RUNTIME_OPS))
        return 0
    return c.run_domain(
        PLUGIN, PDIR, SEED, OPS, execute, system, extra_help="",
        persist=lambda state: _save_bili_state_locked(state, owner="domain"),
    )


if __name__ == "__main__":
    raise SystemExit(main())
