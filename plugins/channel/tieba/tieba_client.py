"""Tieba protocol client: curl transport, HTML/protobuf parsers, QR login, and API operations."""

from __future__ import annotations

import base64
import hashlib
import html
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.parse
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from _shared import common as c  # noqa: E402
from _shared import platform_compat as fcntl

BASE = "https://tieba.baidu.com"
APP_BASE = "https://tiebac.baidu.com"
PASSPORT_BASE = "https://passport.baidu.com"
DEFAULT_IM_URL = "ws://im.tieba.baidu.com:8000"
UA = (
    "Mozilla/5.0 (Linux; Android 13; V2425A) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36"
)
APP_UA = "bdtb for Android 12.60.1.0"
PROTO_UA = "aiotieba/4.8.1"
DEFAULT_GAP_MS = 1200
DEFAULT_BREAKER_MINUTES = 30
DEFAULT_REQUEST_TIMEOUT_S = 20
TBS_TTL_MS = 10 * 60 * 1000
SELF_TTL_MS = 10 * 60 * 1000
QR_TTL_MS = 5 * 60 * 1000
QR_UNICAST_TIMEOUT_S = 2
MAX_REPLY_CHARS = 400
THREAD_CACHE_LIMIT = 200
SECURITY_VERIFICATION = "百度安全验证"
TITLE_PREFIX_RE = re.compile(r"^第(\d+)/(\d+)页,回贴列表-(.*)$")


class TiebaLoginError(c.HttpError):
    """The stored BDUSS is missing, expired, or not recognized as logged in."""


# ---- shared helpers ---------------------------------------------------------------------------------------------- #
def to_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if math.isfinite(value) else default
    if isinstance(value, str) and value.strip():
        text = value.strip()
        try:
            return int(text)
        except ValueError:
            try:
                return int(float(text))
            except (ValueError, OverflowError):
                return default
    return default


def _digits(value: Any, label: str, *, positive: bool = False) -> str:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise ValueError(f"{label} must be a positive integer")
    text = str(value).strip()
    if not text.isdigit():
        raise ValueError(f"{label} must be a positive integer")
    number = int(text)
    if positive and number <= 0:
        raise ValueError(f"{label} must be a positive integer")
    if not positive and number < 0:
        raise ValueError(f"{label} must be a non-negative integer")
    return text


def normalize_bduss(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Tieba BDUSS is required")
    text = re.sub(r"\s+", "", value.strip())
    if re.match(r"^(ssh-|-----BEGIN)", text, re.I):
        raise ValueError("This looks like an SSH key, not a Tieba BDUSS")
    if text.lower().startswith("bduss="):
        text = text[6:].strip()
    if len(text) < 40 or not re.fullmatch(r"[\x21-\x7e]+", text):
        raise ValueError(
            f"Invalid Tieba BDUSS (length {len(text)}); paste the whole BDUSS cookie value"
        )
    return text


def _write_private(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.chmod(name, 0o600)
        os.replace(name, path)
        try:
            path.chmod(0o600)
        except OSError:
            pass
    except BaseException:
        try:
            os.unlink(name)
        except OSError:
            pass
        raise


def _write_private_json(path: Path, value: Any) -> None:
    _write_private(path, (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


def base_url(config: dict[str, Any]) -> str:
    return str(config.get("baseURL") or BASE).rstrip("/")


def app_url(config: dict[str, Any]) -> str:
    return str(config.get("appURL") or APP_BASE).rstrip("/")


def passport_url(config: dict[str, Any]) -> str:
    return str(config.get("passportURL") or PASSPORT_BASE).rstrip("/")


def im_url(config: dict[str, Any]) -> str:
    raw = config.get("imURL") if isinstance(config, dict) else None
    value = raw.strip() if isinstance(raw, str) else ""
    return value.rstrip("/") if value else DEFAULT_IM_URL


def request_gap_ms(config: dict[str, Any]) -> int:
    raw = config.get("requestGapMs", DEFAULT_GAP_MS)
    if isinstance(raw, bool) or raw is None:
        return DEFAULT_GAP_MS
    value = to_int(raw, DEFAULT_GAP_MS)
    return max(0, min(5000, value))


def breaker_minutes(config: dict[str, Any]) -> int:
    raw = config.get("breakerMinutes", DEFAULT_BREAKER_MINUTES)
    if isinstance(raw, bool) or raw is None:
        return DEFAULT_BREAKER_MINUTES
    value = to_int(raw, DEFAULT_BREAKER_MINUTES)
    return max(0, min(720, value))


def request_timeout_s(config: dict[str, Any]) -> int:
    poll = config.get("poll") if isinstance(config.get("poll"), dict) else {}
    raw = poll.get("requestTimeoutS", DEFAULT_REQUEST_TIMEOUT_S)
    if isinstance(raw, bool) or raw is None:
        return DEFAULT_REQUEST_TIMEOUT_S
    value = to_int(raw, DEFAULT_REQUEST_TIMEOUT_S)
    return max(1, min(22, value))


# ---- HTML parsing ------------------------------------------------------------------------------------------------ #
def decode_html(text: str) -> str:
    value = str(text)
    value = re.sub(r"<br\s*/?>", " ", value, flags=re.I)
    value = re.sub(r"<[^>]+>", "", value)
    value = html.unescape(value)
    return value.replace("\xa0", " ")


def parse_list(text: str) -> dict[str, Any]:
    fid_match = re.search(r"fid=(\d+)", text)
    fid = fid_match.group(1) if fid_match else ""
    threads: list[dict[str, str]] = []
    seen: set[str] = set()
    for match in re.finditer(r'<a[^>]+href="/p/(\d+)[^"]*"[^>]*>(.*?)</a>', text, re.S):
        tid = match.group(1)
        title = re.sub(r"\s+", " ", decode_html(match.group(2))).strip()
        if not title or tid in seen:
            continue
        seen.add(tid)
        tail = text[match.end(): match.end() + 400]
        num = re.search(r"ti_num[^>]*>\s*(\d+)", tail)
        threads.append({"id": tid, "title": title, "reply": num.group(1) if num else ""})
    title_match = re.search(r"<title>([^<]+)", text)
    name = html.unescape(title_match.group(1)) if title_match else ""
    name = re.sub(r"_百度贴吧.*$", "", name).strip()
    return {"kw": name, "fid": fid, "threads": threads}


def _push_image(images: list[str], seen: set[str], raw: Any) -> None:
    url = html.unescape(str(raw or ""))
    inner = re.search(r"[?&]src=([^&]+)", url)
    if inner:
        try:
            url = urllib.parse.unquote(inner.group(1))
        except Exception:  # noqa: BLE001
            pass
    if url.startswith("//"):
        url = "https:" + url
    if not re.match(r"^https?://", url):
        return
    if "/editor/images/" in url or "image_emoticon" in url:
        return
    if url in seen:
        return
    seen.add(url)
    images.append(url)


def parse_thread(text: str) -> dict[str, Any]:
    raw_title = re.search(r"<title>([^<]+)", text)
    raw_title_text = html.unescape(raw_title.group(1)).strip() if raw_title else ""
    prefix = TITLE_PREFIX_RE.match(raw_title_text)
    title = (prefix.group(3) if prefix else raw_title_text).strip()
    page_match = re.search(
        r'"offset"\s*:\s*(\d+)\s*,\s*"current_page"\s*:\s*(\d+)\s*,\s*"total_page"\s*:\s*(\d+)',
        text,
    )
    if page_match:
        page, pages = int(page_match.group(2)), int(page_match.group(3))
    elif prefix:
        page, pages = int(prefix.group(1)), int(prefix.group(2))
    else:
        page, pages = 0, 0
    reply_match = re.search(r'"reply_num"\s*:\s*(\d+)', text)
    reply_num = int(reply_match.group(1)) if reply_match else 0
    kw_match = re.search(r'"fname"\s*:\s*"([^"]+)"', text) or re.search(r'[?&]kw=([^&"]+)', text)
    kw = html.unescape(kw_match.group(1)) if kw_match else ""
    fid_match = re.search(r"fid=(\d+)", text)
    fid = fid_match.group(1) if fid_match else ""

    tid_at = [(m.start(), m.group(1)) for m in re.finditer(r'data-tid="(\d+)"', text)]
    num_at = [(m.start(), int(m.group(1))) for m in re.finditer(r'floor_num(?:&quot;|")\s*:\s*(\d+)', text)]
    floors: list[str] = []
    floor_at: list[int] = []
    floor_nos: list[int] = []
    floor_ids: dict[str, str] = {}
    images: list[str] = []
    seen_img: set[str] = set()
    ti = ni = 0
    cur_id = ""
    cur_no = 0
    for match in re.finditer(r'<div class="([^"]*content[^"]*)"[^>]*>(.*?)</div>', text, re.S):
        while ti < len(tid_at) and tid_at[ti][0] < match.start():
            cur_id = tid_at[ti][1]
            ti += 1
        while ni < len(num_at) and num_at[ni][0] < match.start():
            cur_no = num_at[ni][1]
            ni += 1
        if "top_bar" in match.group(1):
            continue
        body = match.group(2)
        content = re.sub(r"\s+", " ", decode_html(body)).strip()
        if content and content not in ("立即下载客户端", "下载客户端"):
            floor_at.append(match.start())
            floors.append(content)
            floor_nos.append(cur_no or 0)
            if cur_no and cur_id:
                floor_ids[str(cur_no)] = cur_id
        for image in re.finditer(r'<img[^>]+(?:data-src|src)="([^"]+)"', body):
            _push_image(images, seen_img, image.group(1))
        for image in re.finditer(r"data-url=['\"]([^'\"]+)['\"]", body):
            _push_image(images, seen_img, image.group(1))

    fr_at = [
        (m.start(), int(m.group(1)) or 0)
        for m in re.finditer(r'<div class="fr_list[^"]*"[^>]*data-list-count="(\d+)"', text)
    ]
    hot_floors: list[dict[str, Any]] = []
    for index, start in enumerate(floor_at):
        end = floor_at[index + 1] if index + 1 < len(floor_at) else len(text)
        replies = next((n for at, n in fr_at if start < at < end), None)
        if replies and replies > 0:
            hot_floors.append(
                {"floor": floor_nos[index] or (index + 1), "replies": replies, "text": floors[index]}
            )
    hot_floors.sort(key=lambda item: item["replies"], reverse=True)
    return {
        "title": title,
        "kw": kw,
        "fid": fid,
        "floors": floors,
        "floorNos": floor_nos,
        "floorIds": floor_ids,
        "page": page,
        "pages": pages,
        "replyNum": reply_num,
        "hotFloors": hot_floors[:5],
        "images": images[:20],
        "imageCount": len(images),
    }


# ---- minimal protobuf -------------------------------------------------------------------------------------------- #
def pb_varint(number: int) -> bytes:
    value = int(number)
    if value < 0:
        raise ValueError("protobuf varint must be non-negative")
    out = bytearray()
    while value > 127:
        out.append((value & 127) | 128)
        value >>= 7
    out.append(value)
    return bytes(out)


def pb_tag(number: int, wire: int) -> bytes:
    return pb_varint((number << 3) | wire)


def pb_int(number: int, value: int) -> bytes:
    return pb_tag(number, 0) + pb_varint(value)


def pb_str(number: int, value: Any) -> bytes:
    data = value if isinstance(value, bytes) else str(value).encode("utf-8")
    return pb_tag(number, 2) + pb_varint(len(data)) + data


def pb_msg(number: int, data: bytes) -> bytes:
    return pb_tag(number, 2) + pb_varint(len(data)) + data


def pb_read_varint(buf: bytes, pos: int) -> tuple[int, int]:
    value = 0
    shift = 0
    pointer = pos
    while pointer < len(buf):
        byte = buf[pointer]
        pointer += 1
        value |= (byte & 127) << shift
        if not (byte & 128):
            return value, pointer
        shift += 7
        if shift > 63:
            break
    return 0, pointer


def pb_fields(buf: bytes) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    pointer = 0
    size = len(buf)
    while pointer < size:
        start = pointer
        tag, pointer = pb_read_varint(buf, pointer)
        if pointer == start:
            break
        number = tag >> 3
        wire = tag & 7
        if number <= 0:
            break
        if wire == 0:
            value, pointer = pb_read_varint(buf, pointer)
            out.append({"no": number, "wire": 0, "v": value})
        elif wire == 2:
            length, pointer = pb_read_varint(buf, pointer)
            out.append({"no": number, "wire": 2, "b": buf[pointer: pointer + length]})
            pointer += length
        elif wire == 1:
            pointer += 8
        elif wire == 5:
            pointer += 4
        else:
            break
    return out


def pb_text(buf: bytes) -> str:
    parts = [
        field["b"].decode("utf-8", "replace")
        for field in pb_fields(buf)
        if field["no"] == 2 and field.get("wire") == 2
    ]
    return "".join(parts).strip()


def encode_page_req(
    *,
    tid: int,
    pid: int = 0,
    pn: int = 1,
    rn: int = 30,
    sort: int = 1,
    bduss: str = "",
    with_comments: bool = False,
    floor_rn: int = 20,
) -> bytes:
    common = pb_int(1, 2) + pb_str(2, "12.64.1.1") + pb_str(10, bduss)
    data = (
        pb_msg(25, common)
        + pb_int(4, tid)
        + pb_int(5, 0)
        + pb_int(6, sort)
        + pb_int(13, rn)
        + pb_int(18, pn)
        + pb_int(8, 1 if with_comments else 0)
        + pb_int(9, floor_rn if with_comments else 0)
        + pb_int(74, 1)
    )
    if pid:
        data += pb_int(7, pid)
    return pb_msg(1, data)


def encode_floor_req(*, tid: int, pid: int = 0, spid: int = 0, pn: int = 1, bduss: str = "") -> bytes:
    common = pb_int(1, 2) + pb_str(2, "22.12.1.0") + pb_str(10, bduss)
    data = pb_int(1, tid) + pb_int(4, pn) + pb_msg(9, common)
    if pid:
        data += pb_int(2, pid)
    if spid:
        data += pb_int(3, spid)
    return pb_msg(1, data)


def encode_add_post(
    *,
    tid: Any,
    fid: Any,
    kw: str,
    content: str,
    tbs: str,
    bduss: str,
    quote_id: Any,
    sub_post_id: Any = "0",
    reply_uid: Any = "",
    name_show: str = "",
) -> bytes:
    common = pb_int(1, 2) + pb_str(2, "22.12.1.0") + pb_str(10, bduss) + pb_str(11, tbs)
    data = b"".join(
        [
            pb_msg(1, common),
            pb_str(4, tbs),
            pb_str(19, content),
            pb_str(26, str(fid)),
            pb_str(30, kw),
            pb_str(45, str(tid)),
            pb_str(46, str(quote_id)),
            pb_str(49, str(quote_id)),
            pb_str(50, str(sub_post_id)),
            pb_str(20, str(reply_uid)),
            pb_str(48, "0"),
            pb_str(6, "1"),
            pb_str(18, "1"),
            pb_str(16, "12"),
        ]
    )
    if name_show:
        data += pb_str(58, name_show)
    return pb_msg(1, data)


def encode_add_floor(
    *,
    tid: Any,
    fid: Any,
    kw: str,
    content: str,
    tbs: str,
    bduss: str,
    name_show: str = "",
) -> bytes:
    common = pb_int(1, 2) + pb_str(2, "22.12.1.0") + pb_str(10, bduss) + pb_str(11, tbs)
    data = b"".join(
        [
            pb_msg(1, common),
            pb_str(4, tbs),
            pb_str(19, content),
            pb_str(26, str(fid)),
            pb_str(30, kw),
            pb_str(45, str(tid)),
            pb_str(48, "0"),
            pb_str(6, "1"),
            pb_str(18, "1"),
            pb_str(16, "12"),
            pb_str(55, "13"),
        ]
    )
    if name_show:
        data += pb_str(58, name_show)
    return pb_msg(1, data)


def parse_page_response(buf: bytes) -> list[dict[str, Any]]:
    posts: list[dict[str, Any]] = []
    for top in pb_fields(buf):
        if top["no"] != 2 or top.get("wire") != 2:
            continue
        for data in pb_fields(top["b"]):
            if data["no"] != 6 or data.get("wire") != 2:
                continue
            floor = likes = subs = 0
            text = ""
            post_id = author_id = 0
            sub_ids: list[int] = []
            for field in pb_fields(data["b"]):
                number = field["no"]
                if number == 1 and field["wire"] == 0:
                    post_id = field["v"]
                elif number == 3 and field["wire"] == 0:
                    floor = field["v"]
                elif number == 19 and field["wire"] == 0:
                    author_id = field["v"]
                elif number == 13 and field["wire"] == 0:
                    subs = field["v"]
                elif number == 37 and field.get("wire") == 2:
                    for agree in pb_fields(field["b"]):
                        if agree["no"] == 1 and agree["wire"] == 0:
                            likes = agree["v"]
                elif number == 5 and field.get("wire") == 2:
                    text += pb_text(field["b"])
                elif number == 15 and field.get("wire") == 2:
                    for sub in pb_fields(field["b"]):
                        if sub["no"] == 2 and sub.get("wire") == 2:
                            for item in pb_fields(sub["b"]):
                                if item["no"] == 1 and item["wire"] == 0:
                                    sub_ids.append(item["v"])
            if floor:
                posts.append(
                    {
                        "id": post_id,
                        "floor": floor,
                        "authorId": author_id,
                        "likes": likes,
                        "replies": subs,
                        "subIds": sub_ids,
                        "text": text[:200],
                    }
                )
    return posts


def pb_user_name(buf: bytes) -> dict[str, Any]:
    uid = 0
    name = ""
    show = ""
    portrait = ""
    for field in pb_fields(buf):
        if field["no"] == 2 and field["wire"] == 0:
            uid = field["v"]
        elif field["no"] == 3 and field.get("wire") == 2:
            name = field["b"].decode("utf-8", "replace")
        elif field["no"] == 4 and field.get("wire") == 2:
            show = field["b"].decode("utf-8", "replace")
        elif field["no"] == 5 and field.get("wire") == 2:
            portrait = field["b"].decode("utf-8", "replace")
    return {"id": uid, "name": name, "nameShow": show or name, "portrait": portrait}


def parse_floor_response(buf: bytes) -> list[dict[str, Any]]:
    subs: list[dict[str, Any]] = []
    for top in pb_fields(buf):
        if top["no"] != 2 or top.get("wire") != 2:
            continue
        for data in pb_fields(top["b"]):
            if data["no"] != 4 or data.get("wire") != 2:
                continue
            sub_id = floor = agree = timestamp = 0
            text = ""
            author: dict[str, Any] = {"id": 0, "name": "", "nameShow": "", "portrait": ""}
            for field in pb_fields(data["b"]):
                number = field["no"]
                if number == 1 and field["wire"] == 0:
                    sub_id = field["v"]
                elif number == 2 and field.get("wire") == 2:
                    text += pb_text(field["b"])
                elif number == 3 and field["wire"] == 0:
                    timestamp = field["v"]
                elif number == 6 and field["wire"] == 0:
                    floor = field["v"]
                elif number == 7 and field.get("wire") == 2:
                    author = pb_user_name(field["b"])
                elif number == 9 and field.get("wire") == 2:
                    for rating in pb_fields(field["b"]):
                        if rating["no"] == 1 and rating["wire"] == 0:
                            agree = rating["v"]
            if sub_id:
                subs.append(
                    {
                        "id": sub_id,
                        "text": text,
                        "floor": floor,
                        "agree": agree,
                        "time": timestamp,
                        "author": author,
                    }
                )
    return subs


def parse_add_post_response(buf: bytes) -> dict[str, Any]:
    errno = 0
    errmsg = ""
    pid = ""
    for field in pb_fields(buf):
        if field["no"] == 1 and field.get("wire") == 2:
            for item in pb_fields(field["b"]):
                if item["no"] == 1 and item["wire"] == 0:
                    errno = item["v"]
                elif item["no"] == 2 and item.get("wire") == 2:
                    errmsg = item["b"].decode("utf-8", "replace")
        elif field["no"] == 2 and field.get("wire") == 2:
            for item in pb_fields(field["b"]):
                if item["no"] == 3 and item.get("wire") == 2:
                    pid = item["b"].decode("utf-8", "replace")
    return {"errno": errno, "errmsg": errmsg, "pid": pid}


# ---- @ mention mapping ------------------------------------------------------------------------------------------- #
def map_at(row: dict[str, Any]) -> dict[str, Any]:
    replyer = row.get("replyer") if isinstance(row.get("replyer"), dict) else {}
    name = str(replyer.get("name") or "")
    return {
        "fname": str(row.get("fname") or ""),
        "fid": to_int(row.get("fid") or 0),
        "tid": str(row.get("thread_id") or ""),
        "pid": str(row.get("post_id") or ""),
        "quotePid": str(row.get("quote_pid") or ""),
        "time": to_int(row.get("time") or 0),
        "isFloor": str(row.get("is_floor") or "") == "1",
        "type": str(row.get("type") or ""),
        "content": str(row.get("content") or ""),
        "title": str(row.get("title") or ""),
        "replyer": {
            "id": to_int(replyer.get("id") or 0),
            "name": name,
            "nameShow": str(replyer.get("name_show") or name),
            "portrait": str(replyer.get("portrait") or ""),
        },
    }


# ---- QR login parsing -------------------------------------------------------------------------------------------- #
def parse_qr_channel(text: str) -> dict[str, Any] | None:
    try:
        payload = json.loads(text)
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    try:
        errno = int(payload.get("errno", 0) or 0)
    except (TypeError, ValueError):
        errno = 0
    channel_v = payload.get("channel_v")
    if isinstance(channel_v, str):
        if not channel_v.strip():
            channel_v = None
        else:
            try:
                channel_v = json.loads(channel_v)
            except ValueError:
                return None
    if not isinstance(channel_v, dict) or channel_v.get("status") is None:
        return {"errno": errno, "status": None, "v": ""}
    try:
        status = int(channel_v.get("status"))
    except (TypeError, ValueError):
        return {"errno": errno, "status": None, "v": ""}
    return {"errno": errno, "status": status, "v": str(channel_v.get("v") or "")}


def parse_qr_exchange(text: str) -> dict[str, str]:
    source = str(text or "")

    def pick(pattern: str) -> str:
        match = re.search(pattern, source, re.I)
        return match.group(1) if match else ""

    bduss = pick(r"set-cookie:\s*BDUSS=([^;\r\n]+)") or pick(
        r"""["']bduss["']\s*:\s*["']([^"']+)["']"""
    )
    stoken = pick(r"set-cookie:\s*STOKEN=([^;\r\n]+)") or pick(
        r"""["']stoken["']\s*:\s*["']([^"']+)["']"""
    )
    msg = pick(r"""(?:"|')?msg(?:"|')?\s*:\s*(?:"|')([^"']+)(?:"|')""")
    return {"bduss": bduss.strip(), "stoken": stoken.strip(), "msg": msg}


def _encode_qr_key(sign: str, tpl: str, gid: str, at: int) -> str:
    payload = json.dumps(
        {"sign": sign, "tpl": tpl, "gid": gid, "at": at}, separators=(",", ":")
    ).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def _decode_qr_key(key: Any) -> dict[str, Any]:
    raw = c.need(key, "key")
    try:
        padding = "=" * (-len(raw) % 4)
        data = json.loads(base64.urlsafe_b64decode(raw + padding).decode("utf-8"))
    except Exception:  # noqa: BLE001
        raise ValueError("Invalid QR login key") from None
    if not isinstance(data, dict):
        raise ValueError("Invalid QR login key")
    sign, tpl, gid = data.get("sign"), data.get("tpl"), data.get("gid")
    at = data.get("at")
    if (
        not isinstance(sign, str)
        or not sign
        or not isinstance(tpl, str)
        or not tpl
        or not isinstance(gid, str)
        or not gid
        or isinstance(at, bool)
        or not isinstance(at, int)
    ):
        raise ValueError("Invalid QR login key")
    return {"sign": sign, "tpl": tpl, "gid": gid, "at": at}


# ---- curl -------------------------------------------------------------------------------------------------------- #
def _curl_command(args: list[str], timeout_s: float) -> tuple[int, bytes, bytes]:
    try:
        proc = subprocess.run(["curl", *args], capture_output=True, timeout=timeout_s)
    except FileNotFoundError:
        raise c.HttpError("curl is required for Tieba requests", rejected=False) from None
    except subprocess.TimeoutExpired:
        return 28, b"", b"timeout"
    return proc.returncode, proc.stdout, proc.stderr


@contextmanager
def _curl_url_config(url: str) -> Iterator[Path]:
    escaped = url.replace("\\", "\\\\").replace('"', '\\"')
    fd, name = tempfile.mkstemp(prefix="tieba-url-", suffix=".curl")
    path = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(f'url = "{escaped}"\n')
        os.chmod(path, 0o600)
        yield path
    finally:
        try:
            path.unlink()
        except OSError:
            pass


def _passport_get(
    url: str,
    *,
    max_time: float = 20,
    output_file: Path | None = None,
    include_headers: bool = False,
) -> tuple[int, bytes, bytes]:
    args = ["-sS", "-A", UA, "-H", "Accept-Language: zh-CN,zh;q=0.9", "-m", str(int(max_time))]
    if include_headers:
        args.append("-i")
    if output_file is not None:
        args += ["-o", str(output_file)]
    with _curl_url_config(url) as config_path:
        args += ["-K", str(config_path)]
        return _curl_command(args, max_time + 5)


class TiebaClient:
    def __init__(self, pdir: Path, account: str, config: dict[str, Any] | None = None) -> None:
        self.pdir = Path(pdir)
        self.account = account
        self.config = config if isinstance(config, dict) else {}

    # ---- state paths -------------------------------------------------------------------------------------------- #
    def credential_path(self) -> Path:
        return c.channel_credential_path(self.pdir, self.account)

    def jar_path(self) -> Path:
        return self.credential_path().with_suffix(".jar")

    def state_dir(self) -> Path:
        return c.installed_dir(self.pdir) / "state"

    def cache_path(self) -> Path:
        return self.state_dir() / "cache" / f"{self.account}.json"

    def cooldown_path(self) -> Path:
        return self.state_dir() / "cooldown.json"

    def rate_path(self) -> Path:
        return self.state_dir() / "rate.json"

    def request_lock_path(self) -> Path:
        return self.state_dir() / "request.lock"

    # ---- credentials -------------------------------------------------------------------------------------------- #
    def credentials(self) -> dict[str, Any]:
        return c.read_channel_credential(self.pdir, self.account)

    def bduss(self, credential: dict[str, Any] | None = None) -> str:
        values = credential if credential is not None else self.credentials()
        return normalize_bduss(values.get("bduss"))

    def store_identity(self, uid: Any, name: str) -> None:
        credential = self.credentials()
        if not credential.get("bduss"):
            return
        updated = {**credential, "uid": str(uid), "name": str(name or "")}
        if updated != credential:
            c.write_channel_credential(self.pdir, self.account, updated)

    # ---- cache -------------------------------------------------------------------------------------------------- #
    def _cache_read(self) -> dict[str, Any]:
        value = c.read_json(self.cache_path(), {})
        return value if isinstance(value, dict) else {}

    @contextmanager
    def _cache_write(self) -> Iterator[dict[str, Any]]:
        path = self.cache_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = path.parent / f".{self.account}.lock"
        with lock_path.open("a+") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                cache = c.read_json(path, {})
                if not isinstance(cache, dict):
                    cache = {}
                yield cache
                _write_private_json(path, cache)
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def cached_fid(self, kw: Any) -> str:
        if not isinstance(kw, str) or not kw:
            return ""
        fids = self._cache_read().get("fids")
        value = fids.get(kw) if isinstance(fids, dict) else None
        if isinstance(value, bool) or not isinstance(value, (str, int)):
            return ""
        text = str(value)
        return text if text.isdigit() else ""

    def cache_threads(self, entries: list[tuple[str, str | None, str | None]]) -> None:
        clean = [
            (tid, kw or "", str(fid) if fid else "")
            for tid, kw, fid in entries
            if isinstance(tid, str) and tid.isdigit()
        ]
        if not clean:
            return
        now = c.now_ms()
        with self._cache_write() as cache:
            threads = cache.get("threads")
            if not isinstance(threads, dict):
                threads = {}
            fids = cache.get("fids")
            if not isinstance(fids, dict):
                fids = {}
            for tid, kw, fid in clean:
                current = threads.get(tid) if isinstance(threads.get(tid), dict) else {}
                entry = {
                    "kw": kw or str(current.get("kw") or ""),
                    "fid": fid or str(current.get("fid") or ""),
                    "at": now,
                }
                threads[tid] = entry
                if entry["kw"] and entry["fid"]:
                    fids[entry["kw"]] = entry["fid"]
            if len(threads) > THREAD_CACHE_LIMIT:
                ordered = sorted(
                    threads.items(),
                    key=lambda pair: to_int(pair[1].get("at")) if isinstance(pair[1], dict) else 0,
                    reverse=True,
                )
                threads = dict(ordered[:THREAD_CACHE_LIMIT])
            cache["threads"] = threads
            cache["fids"] = fids

    def cache_thread(self, tid: str, kw: str | None = None, fid: str | None = None) -> None:
        self.cache_threads([(tid, kw, fid)])

    def cached_thread(self, tid: str) -> dict[str, str]:
        threads = self._cache_read().get("threads")
        item = threads.get(tid) if isinstance(threads, dict) else None
        if not isinstance(item, dict):
            return {}
        result: dict[str, str] = {}
        if isinstance(item.get("kw"), str) and item["kw"]:
            result["kw"] = item["kw"]
        if isinstance(item.get("fid"), str) and item["fid"]:
            result["fid"] = item["fid"]
        return result

    # ---- cooldown and request spacing --------------------------------------------------------------------------- #
    def cooldown_remaining_ms(self) -> int:
        data = c.read_json(self.cooldown_path(), {})
        until = data.get("until") if isinstance(data, dict) else None
        if isinstance(until, bool) or not isinstance(until, (int, float)):
            return 0
        return max(0, int(until) - c.now_ms())

    def trip_cooldown(self, reason: str) -> int:
        minutes = breaker_minutes(self.config)
        if minutes <= 0:
            return 0
        until = c.now_ms() + minutes * 60_000
        _write_private_json(
            self.cooldown_path(), {"until": until, "reason": reason, "at": c.now_ms()}
        )
        return until

    def _check_cooldown(self) -> None:
        remaining = self.cooldown_remaining_ms()
        if remaining <= 0:
            return
        minutes = max(1, math.ceil(remaining / 60_000))
        raise c.HttpError(
            f"Tieba risk-control cooldown is active: wait about {minutes} minute(s) after a Baidu security verification",
            rejected=True,
        )

    def _blocked_error(self) -> c.HttpError:
        self.trip_cooldown(SECURITY_VERIFICATION)
        minutes = breaker_minutes(self.config)
        if minutes > 0:
            message = f"Tieba returned a Baidu security verification page; request paused for {minutes} minute(s)"
        else:
            message = "Tieba returned a Baidu security verification page"
        return c.HttpError(message, rejected=True)

    @contextmanager
    def _request_slot(self) -> Iterator[None]:
        self._check_cooldown()
        lock_path = self.request_lock_path()
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a+") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                self._check_cooldown()
                gap = request_gap_ms(self.config)
                if gap > 0:
                    last = c.read_json(self.rate_path(), {})
                    last_at = last.get("lastAt") if isinstance(last, dict) else None
                    if isinstance(last_at, int) and not isinstance(last_at, bool) and last_at > 0:
                        wait_ms = last_at + gap - c.now_ms()
                        if wait_ms > 0:
                            time.sleep(wait_ms / 1000.0)
                    _write_private_json(self.rate_path(), {"lastAt": c.now_ms()})
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    # ---- transport ---------------------------------------------------------------------------------------------- #
    @contextmanager
    def _temp_payload(self, data: bytes, *, suffix: str) -> Iterator[Path]:
        fd, name = tempfile.mkstemp(prefix="tieba-", suffix=suffix)
        path = Path(name)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
            os.chmod(path, 0o600)
            yield path
        finally:
            try:
                path.unlink()
            except OSError:
                pass

    def _sync_jar(self, bduss: str) -> Path:
        path = self.jar_path()
        try:
            lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line]
        except OSError:
            lines = []
        lines = [
            line
            for line in lines
            if not (len(line.split("\t")) >= 7 and line.split("\t")[5] == "BDUSS")
        ]
        host = urllib.parse.urlsplit(base_url(self.config)).hostname or "tieba.baidu.com"
        if host == "baidu.com" or host.endswith(".baidu.com"):
            domain, sub = ".baidu.com", "TRUE"
        else:
            domain, sub = host, "FALSE"
        lines.append(f"{domain}\t{sub}\t/\tFALSE\t4102444800\tBDUSS\t{bduss}")
        _write_private(path, ("\n".join(lines) + "\n").encode("utf-8"))
        return path

    def request_html(
        self,
        url: str,
        *,
        form: dict[str, Any] | None = None,
        referer: str | None = None,
    ) -> str:
        credential = self.credentials()
        bduss = self.bduss(credential)
        timeout_s = request_timeout_s(self.config)
        base = base_url(self.config)
        with self._request_slot():
            jar = self._sync_jar(bduss)
            args = [
                "-sS",
                "-L",
                "--max-time",
                str(timeout_s),
                "-A",
                UA,
                "-b",
                str(jar),
                "-c",
                str(jar),
                "-H",
                "Accept-Language: zh-CN,zh;q=0.9",
                "-H",
                f"Referer: {referer or base + '/'}",
            ]
            if form is not None:
                data = urllib.parse.urlencode(
                    [(str(key), str(value)) for key, value in form.items()]
                ).encode("utf-8")
                with self._temp_payload(data, suffix=".form") as payload:
                    args += [
                        "-X",
                        "POST",
                        "--data-binary",
                        f"@{payload}",
                        "-H",
                        "Content-Type: application/x-www-form-urlencoded",
                        url,
                    ]
                    code, out, err = _curl_command(args, timeout_s + 5)
            else:
                args.append(url)
                code, out, err = _curl_command(args, timeout_s + 5)
            if code == 28:
                raise c.HttpError("Tieba request timed out", rejected=False)
            if code != 0:
                detail = err.decode("utf-8", "replace").strip()[:160]
                raise c.HttpError(
                    f"Tieba request failed (curl exit {code}){': ' + detail if detail else ''}",
                    rejected=False,
                )
            text = out.decode("utf-8", "replace")
            if SECURITY_VERIFICATION in text:
                raise self._blocked_error()
            return text

    def app_post(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        bduss = self.bduss()
        timeout_s = request_timeout_s(self.config)
        payload = {str(key): str(value) for key, value in params.items()}
        payload["BDUSS"] = bduss
        source = "".join(f"{key}={payload[key]}" for key in sorted(payload))
        payload["sign"] = hashlib.md5((source + "tiebaclient!!!").encode("utf-8")).hexdigest()
        body = urllib.parse.urlencode(list(payload.items())).encode("utf-8")
        url = app_url(self.config) + path
        with self._request_slot():
            with self._temp_payload(body, suffix=".form") as temp:
                args = [
                    "-sS",
                    "-L",
                    "--max-time",
                    str(timeout_s),
                    "-A",
                    APP_UA,
                    "-H",
                    "Content-Type: application/x-www-form-urlencoded",
                    "-X",
                    "POST",
                    "--data-binary",
                    f"@{temp}",
                    url,
                ]
                code, out, err = _curl_command(args, timeout_s + 5)
            if code == 28:
                raise c.HttpError("Tieba app request timed out", rejected=False)
            if code != 0:
                detail = err.decode("utf-8", "replace").strip()[:160]
                raise c.HttpError(
                    f"Tieba app request failed (curl exit {code}){': ' + detail if detail else ''}",
                    rejected=False,
                )
            text = out.decode("utf-8", "replace")
            if SECURITY_VERIFICATION in text:
                raise self._blocked_error()
            try:
                value = json.loads(text)
            except ValueError:
                raise c.HttpError(
                    f"Tieba app endpoint returned no JSON: {text[:120]}", rejected=False
                ) from None
            if not isinstance(value, dict):
                raise c.HttpError("Tieba app endpoint returned an invalid JSON payload", rejected=False)
            return value

    def app_proto(self, path: str, payload: bytes) -> bytes:
        timeout_s = request_timeout_s(self.config)
        url = app_url(self.config) + path
        with self._request_slot():
            with self._temp_payload(payload, suffix=".bin") as temp:
                args = [
                    "-sS",
                    "--compressed",
                    "--max-time",
                    str(timeout_s),
                    "-X",
                    "POST",
                    "-A",
                    PROTO_UA,
                    "-H",
                    "x_bd_data_type: protobuf",
                    "-H",
                    "Expect:",
                    "-F",
                    f"data=@{temp};filename=file",
                    url,
                ]
                code, out, err = _curl_command(args, timeout_s + 5)
            if code == 28:
                raise c.HttpError("Tieba protobuf request timed out", rejected=False)
            if code != 0:
                detail = err.decode("utf-8", "replace").strip()[:160]
                raise c.HttpError(
                    f"Tieba protobuf request failed (curl exit {code}){': ' + detail if detail else ''}",
                    rejected=False,
                )
            if SECURITY_VERIFICATION in out.decode("utf-8", "replace"):
                raise self._blocked_error()
            return out

    # ---- account ------------------------------------------------------------------------------------------------ #
    def tbs(self, *, force: bool = False) -> str:
        if not force:
            cache = self._cache_read()
            value = cache.get("tbs")
            at = cache.get("tbsAt")
            if (
                isinstance(value, str)
                and value
                and isinstance(at, int)
                and not isinstance(at, bool)
                and 0 <= c.now_ms() - at < TBS_TTL_MS
            ):
                return value
        text = self.request_html(f"{base_url(self.config)}/dc/common/tbs")
        try:
            payload = json.loads(text)
        except ValueError:
            raise c.HttpError("Tieba tbs endpoint did not return JSON", rejected=False) from None
        if not isinstance(payload, dict):
            raise c.HttpError("Tieba tbs endpoint returned invalid JSON", rejected=False)
        if str(payload.get("is_login")) != "1":
            raise TiebaLoginError("Tieba BDUSS is not logged in or has expired", rejected=True)
        value = str(payload.get("tbs") or "")
        if not value:
            raise c.HttpError("Tieba tbs endpoint returned no tbs", rejected=True)
        with self._cache_write() as cache:
            cache["tbs"] = value
            cache["tbsAt"] = c.now_ms()
        return value

    def self_info(self, *, force: bool = False) -> dict[str, Any]:
        if not force:
            cached = self._cache_read().get("self")
            if isinstance(cached, dict):
                at = cached.get("at")
                uid = cached.get("id")
                if (
                    isinstance(at, int)
                    and not isinstance(at, bool)
                    and 0 <= c.now_ms() - at < SELF_TTL_MS
                    and isinstance(uid, int)
                    and not isinstance(uid, bool)
                    and uid > 0
                ):
                    return {
                        "id": uid,
                        "name": str(cached.get("name") or ""),
                        "nameShow": str(cached.get("nameShow") or ""),
                    }
        text = self.request_html(f"{base_url(self.config)}/mo/q/newmoindex?need_user=1")
        try:
            payload = json.loads(text)
        except ValueError:
            raise c.HttpError("Tieba login info is not JSON", rejected=False) from None
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            data = {}
        uid = to_int(data.get("id") or data.get("uid") or 0)
        if uid <= 0:
            raise TiebaLoginError("Tieba login info has no user id (BDUSS may be expired)", rejected=True)
        info = {
            "id": uid,
            "name": str(data.get("name") or ""),
            "nameShow": str(data.get("name_show") or data.get("name") or ""),
        }
        with self._cache_write() as cache:
            cache["self"] = {**info, "at": c.now_ms()}
        return info

    def whoami(self, *, force: bool = False) -> dict[str, Any]:
        credential = self.credentials()
        raw = credential.get("bduss")
        if not isinstance(raw, str) or not raw.strip():
            return {"loggedIn": False}
        try:
            self.bduss(credential)
            self.tbs(force=force)
            info = self.self_info(force=force)
        except TiebaLoginError as exc:
            return {"loggedIn": False, "error": str(exc)}
        return {
            "loggedIn": True,
            "uid": str(info["id"]),
            "name": info["name"],
            "nameShow": info["nameShow"],
        }

    def _self_name_show(self) -> str:
        try:
            return str(self.self_info().get("nameShow") or "")
        except Exception:  # noqa: BLE001
            return ""

    # ---- reading ------------------------------------------------------------------------------------------------ #
    def list_bar(self, kw: Any, pn: int = 0) -> dict[str, Any]:
        name = c.need(kw, "kw")
        query = urllib.parse.urlencode({"kw": name, "pn": str(pn)})
        text = self.request_html(f"{base_url(self.config)}/mo/q/m?{query}")
        parsed = parse_list(text)
        fid = parsed.get("fid") or ""
        if fid and fid.isdigit():
            with self._cache_write() as cache:
                fids = cache.get("fids")
                if not isinstance(fids, dict):
                    fids = {}
                fids[name] = fid
                cache["fids"] = fids
        return {"kw": parsed.get("kw") or name, "fid": fid, "threads": parsed["threads"]}

    def read_thread(self, tid: Any, page: int = 1) -> dict[str, Any]:
        tid_text = _digits(tid, "tid", positive=True)
        page = max(1, int(page))
        offset = (page - 1) * 30
        base = base_url(self.config)
        query = urllib.parse.urlencode({"kz": tid_text, "pn": str(offset)})
        text = self.request_html(f"{base}/mo/q/m?{query}", referer=f"{base}/p/{tid_text}")
        parsed = parse_thread(text)
        if not parsed["page"]:
            parsed["page"] = page
        parsed["floorNos"] = [n or offset + index + 1 for index, n in enumerate(parsed["floorNos"])]
        parsed["tid"] = tid_text
        kw = parsed.get("kw") or ""
        fid = parsed.get("fid") or ""
        if kw or fid:
            self.cache_thread(tid_text, kw=kw or None, fid=fid or None)
        return parsed

    def hot_replies(
        self,
        tid: Any,
        *,
        rn: int = 30,
        pn: int = 1,
        with_comments: bool = False,
        sort: int = 1,
        pid: Any = 0,
    ) -> list[dict[str, Any]]:
        tid_text = _digits(tid, "tid", positive=True)
        payload = encode_page_req(
            tid=int(tid_text),
            pid=to_int(pid) or 0,
            pn=int(pn),
            rn=int(rn),
            sort=int(sort),
            bduss=self.bduss(),
            with_comments=bool(with_comments),
        )
        buf = self.app_proto("/c/f/pb/page?cmd=302001", payload)
        posts = parse_page_response(buf)
        posts.sort(key=lambda item: to_int(item.get("likes")), reverse=True)
        return posts

    def get_sub_replies(self, tid: Any, pid: Any, *, pn: int = 1) -> list[dict[str, Any]]:
        tid_text = _digits(tid, "tid", positive=True)
        pid_number = to_int(pid)
        if pid_number <= 0:
            raise ValueError("pid must be a positive integer")
        payload = encode_floor_req(
            tid=int(tid_text), pid=pid_number, pn=int(pn), bduss=self.bduss()
        )
        buf = self.app_proto("/c/f/pb/floor?cmd=302002", payload)
        return parse_floor_response(buf)

    def ats_raw(self, pn: int = 1) -> list[dict[str, Any]]:
        payload = self.app_post(
            "/c/u/feed/atme", {"_client_version": "22.12.1.0", "pn": str(int(pn))}
        )
        error = payload.get("error") if isinstance(payload.get("error"), dict) else {}
        errno = to_int(error.get("errno"), to_int(payload.get("error_code"), 0))
        if errno != 0:
            message = error.get("errmsg") or payload.get("error_msg") or f"errno {errno}"
            raise c.HttpError(f"Tieba @ mention feed returned an error: {message}", rejected=False)
        rows = payload.get("at_list")
        if not isinstance(rows, list):
            return []
        return [row for row in rows if isinstance(row, dict)]

    def ats(self, pn: int = 1) -> list[dict[str, Any]]:
        rows = self.ats_raw(pn)
        mentions = [map_at(row) for row in rows]
        self.cache_threads(
            [
                (
                    mention["tid"],
                    mention["fname"],
                    str(mention["fid"]) if mention["fid"] > 0 else "",
                )
                for mention in mentions
                if mention["tid"] and mention["fname"]
            ]
        )
        return mentions

    def find_floor_of_sub_post(self, tid: Any, sub_post_id: Any) -> str:
        target = to_int(sub_post_id)
        if target <= 0:
            return ""
        for post in self.hot_replies(tid, rn=100, with_comments=True):
            if target in post.get("subIds", []):
                return str(post.get("id") or "")
        return ""

    # ---- writing ------------------------------------------------------------------------------------------------ #
    def sign(self, kw: Any) -> dict[str, Any]:
        name = c.need(kw, "kw")
        token = self.tbs()
        base = base_url(self.config)
        text = self.request_html(
            f"{base}/sign/add",
            form={"ie": "utf-8", "kw": name, "tbs": token},
            referer=f"{base}/f?kw={urllib.parse.quote(name)}",
        )
        try:
            payload = json.loads(text)
        except ValueError:
            raise c.HttpError(
                f"Tieba sign endpoint returned non-JSON: {text[:120]}", rejected=False
            ) from None
        if not isinstance(payload, dict):
            raise c.HttpError("Tieba sign endpoint returned invalid JSON", rejected=False)
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        no = to_int(payload.get("no"), -1)
        errno = to_int(data.get("errno"), 0)
        if no != 0 or errno != 0:
            message = str(data.get("errmsg") or payload.get("error") or "Sign-in failed")
            return {"ok": False, "kw": name, "msg": message}
        rank = data.get("current_rank_info") if isinstance(data.get("current_rank_info"), dict) else {}
        return {"ok": True, "kw": name, "count": rank.get("sign_count")}

    def follow(self, kw: Any, *, action: str = "follow", fid: Any = None) -> dict[str, Any]:
        name = c.need(kw, "kw")
        if action not in ("follow", "unfollow"):
            raise ValueError("action must be follow or unfollow")
        fid_text = ""
        if fid not in (None, ""):
            fid_text = _digits(fid, "fid", positive=True)
        else:
            fid_text = self.cached_fid(name)
        if not fid_text:
            fid_text = str(self.list_bar(name).get("fid") or "")
        if not fid_text.isdigit() or int(fid_text) <= 0:
            raise ValueError(f"Cannot resolve fid for forum: {name}")
        token = self.tbs()
        path = "/c/c/forum/like" if action == "follow" else "/c/c/forum/unfavolike"
        payload = self.app_post(path, {"fid": fid_text, "tbs": token})
        error = payload.get("error") if isinstance(payload.get("error"), dict) else {}
        errno = to_int(error.get("errno"), to_int(payload.get("error_code"), 0))
        if errno != 0:
            message = error.get("errmsg") or payload.get("error_msg") or f"Tieba {action} failed ({errno})"
            raise c.HttpError(str(message), rejected=True)
        with self._cache_write() as cache:
            fids = cache.get("fids")
            if not isinstance(fids, dict):
                fids = {}
            fids[name] = fid_text
            cache["fids"] = fids
        return {"ok": True, "kw": name, "fid": fid_text}

    def followed_forums_page(self, page: int = 1, page_size: int = 200) -> tuple[list[dict[str, str]], bool]:
        payload = self.app_post(
            "/c/f/forum/like",
            {
                "_client_version": "12.60.1.0",
                "friend_uid": "0",
                "page_no": str(page),
                "page_size": str(page_size),
            },
        )
        code = to_int(payload.get("error_code"), 0)
        if code != 0:
            message = payload.get("error_msg") or f"Tieba followed forums failed ({code})"
            raise c.HttpError(str(message), rejected=False)
        forum_list = payload.get("forum_list") if isinstance(payload.get("forum_list"), dict) else {}
        forums: list[dict[str, str]] = []
        for key in ("non-gconforum", "gconforum"):
            items = forum_list.get(key)
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict):
                    continue
                name = item.get("name") or item.get("forum_name") or ""
                name_text = name.strip() if isinstance(name, str) else ""
                raw_id = item.get("id") or item.get("forum_id") or item.get("fid") or ""
                fid_text = "" if isinstance(raw_id, bool) else str(raw_id).strip()
                if not fid_text.isdigit():
                    fid_text = ""
                if fid_text or name_text:
                    forums.append({"id": fid_text, "name": name_text})
        more = payload.get("has_more")
        has_more = more is True or (
            not isinstance(more, bool) and str(more).strip() not in ("", "0", "None")
        )
        return forums, has_more

    def thread_forum(self, tid: Any, *, kw: Any = None, fid: Any = None) -> dict[str, str]:
        tid_text = _digits(tid, "tid", positive=True)
        cached = self.cached_thread(tid_text)
        kw_text = kw.strip() if isinstance(kw, str) and kw.strip() else cached.get("kw", "")
        fid_text = (
            _digits(fid, "fid", positive=True)
            if fid not in (None, "")
            else cached.get("fid", "")
        )
        if not kw_text or not fid_text:
            if not kw_text:
                try:
                    info = self.read_thread(tid_text, 1)
                except c.HttpError as exc:
                    raise c.HttpError(
                        f"Tieba could not resolve thread {tid_text}: {exc}", rejected=True
                    ) from None
                kw_text = kw_text or info.get("kw") or ""
                fid_text = fid_text or info.get("fid") or ""
            else:
                self.cache_thread(tid_text, kw=kw_text, fid=fid_text or None)
            if kw_text and not fid_text:
                fid_text = self.cached_fid(kw_text)
            if kw_text and not fid_text:
                try:
                    fid_text = str(self.list_bar(kw_text).get("fid") or "")
                except c.HttpError as exc:
                    raise c.HttpError(
                        f"Tieba could not resolve forum {kw_text}: {exc}", rejected=True
                    ) from None
        if not kw_text:
            raise c.HttpError(
                f"Tieba could not determine the forum name for thread {tid_text}", rejected=True
            )
        if not fid_text or not str(fid_text).isdigit():
            raise c.HttpError(
                f"Tieba could not determine the forum fid for {kw_text}", rejected=True
            )
        fid_digits = str(fid_text)
        self.cache_thread(tid_text, kw=kw_text, fid=fid_digits)
        return {"tid": tid_text, "kw": kw_text, "fid": fid_digits}

    def reply_floor(
        self, *, tid: Any, kw: str, fid: Any, content: str
    ) -> dict[str, Any]:
        tid_text = _digits(tid, "tid", positive=True)
        kw_text = c.need(kw, "kw")
        fid_text = _digits(fid, "fid", positive=True)
        text = c.need(content, "text")
        if len(text) > MAX_REPLY_CHARS:
            raise ValueError(f"text must be at most {MAX_REPLY_CHARS} characters")
        bduss = self.bduss()
        try:
            token = self.tbs()
            name_show = self._self_name_show()
        except c.HttpError as exc:
            raise c.HttpError(str(exc), rejected=True) from None
        payload = encode_add_floor(
            tid=tid_text,
            fid=fid_text,
            kw=kw_text,
            content=text,
            tbs=token,
            bduss=bduss,
            name_show=name_show,
        )
        buf = self.app_proto("/c/c/post/add?cmd=309731&format=protobuf", payload)
        result = parse_add_post_response(buf)
        if result["errno"]:
            raise c.HttpError(
                f"Tieba rejected reply: {result['errno']} {result['errmsg']}".strip(),
                rejected=True,
            )
        pid = result["pid"]
        return {
            "messageId": pid,
            "pid": pid,
            "channel": "app",
            "tid": tid_text,
            "kw": kw_text,
            "fid": fid_text,
        }

    def reply_sub(
        self,
        *,
        tid: Any,
        kw: str,
        fid: Any,
        quote_id: Any,
        content: str,
        sub_post_id: Any = "0",
        reply_uid: Any = "",
        reply_name: str = "",
        reply_portrait: str = "",
    ) -> dict[str, Any]:
        tid_text = _digits(tid, "tid", positive=True)
        kw_text = c.need(kw, "kw")
        fid_text = _digits(fid, "fid", positive=True)
        quote_text = _digits(quote_id, "pid", positive=True)
        sub_text = (
            "0"
            if sub_post_id in (None, "", 0, "0")
            else _digits(sub_post_id, "subPid", positive=True)
        )
        text = c.need(content, "text")
        if len(text) > MAX_REPLY_CHARS:
            raise ValueError(f"text must be at most {MAX_REPLY_CHARS} characters")
        if sub_text != "0":
            name = str(reply_name or "").replace("(", "").replace(")", "")
            portrait = str(reply_portrait or "")
            if not name or not portrait:
                raise c.HttpError(
                    "Tieba sub-reply requires replyName and replyPortrait", rejected=True
                )
            text = f"回复 #(reply, {portrait}, {name}) :{text}"
        reply_uid_text = str(reply_uid or "")
        bduss = self.bduss()
        try:
            token = self.tbs()
            name_show = self._self_name_show()
        except c.HttpError as exc:
            raise c.HttpError(str(exc), rejected=True) from None
        payload = encode_add_post(
            tid=tid_text,
            fid=fid_text,
            kw=kw_text,
            content=text,
            tbs=token,
            bduss=bduss,
            quote_id=quote_text,
            sub_post_id=sub_text,
            reply_uid=reply_uid_text,
            name_show=name_show,
        )
        buf = self.app_proto("/c/c/post/add?cmd=309731&format=protobuf", payload)
        result = parse_add_post_response(buf)
        if result["errno"]:
            raise c.HttpError(
                f"Tieba rejected reply: {result['errno']} {result['errmsg']}".strip(),
                rejected=True,
            )
        pid = result["pid"]
        return {
            "messageId": pid,
            "pid": pid,
            "channel": "app",
            "tid": tid_text,
            "kw": kw_text,
            "fid": fid_text,
            "quoteId": quote_text,
            "subPostId": sub_text,
        }

    # ---- QR login ----------------------------------------------------------------------------------------------- #
    def qr_login_start(self) -> dict[str, Any]:
        passport = passport_url(self.config)
        gid = str(uuid.uuid4())
        tpl = "netdisk"
        query = urllib.parse.urlencode(
            {"lp": "pc", "qrloginfrom": "pc", "tpl": tpl, "gid": gid}
        )
        code, out, _err = _passport_get(f"{passport}/v2/api/getqrcode?{query}", max_time=20)
        if code != 0:
            raise RuntimeError(f"Baidu QR login request failed (curl exit {code})")
        try:
            payload = json.loads(out.decode("utf-8", "replace"))
        except ValueError:
            payload = None
        sign = str(payload.get("sign") or "") if isinstance(payload, dict) else ""
        if not sign:
            snippet = out.decode("utf-8", "replace")[:120] or "empty response"
            raise RuntimeError(f"Baidu QR login did not return a sign: {snippet}")
        qr_query = urllib.parse.urlencode({"sign": sign, "lp": "pc", "qrloginfrom": "pc"})
        fd, name = tempfile.mkstemp(prefix="tieba-qr-", suffix=".png")
        os.close(fd)
        temp = Path(name)
        try:
            code, _out, _err = _passport_get(
                f"{passport}/v2/api/qrcode?{qr_query}", max_time=20, output_file=temp
            )
            try:
                png = temp.read_bytes()
            except OSError:
                png = b""
        finally:
            try:
                temp.unlink()
            except OSError:
                pass
        if code != 0 or len(png) < 200:
            raise RuntimeError(f"Baidu QR image download failed ({len(png)} bytes)")
        image = "data:image/png;base64," + base64.b64encode(png).decode("ascii")
        return {"key": _encode_qr_key(sign, tpl, gid, c.now_ms()), "image": image}

    def qr_login_poll(self, key: Any) -> dict[str, Any]:
        session = _decode_qr_key(key)
        if c.now_ms() - session["at"] >= QR_TTL_MS:
            return {"status": "expired"}
        passport = passport_url(self.config)
        query = urllib.parse.urlencode(
            {
                "channel_id": session["sign"],
                "tpl": session["tpl"],
                "gid": session["gid"],
                "_": str(c.now_ms()),
            }
        )
        url = f"{passport}/channel/unicast?{query}"
        args = [
            "-sS",
            "-A",
            UA,
            "-H",
            "Accept-Language: zh-CN,zh;q=0.9",
            "-H",
            "Referer: https://passport.baidu.com/",
            "-m",
            str(QR_UNICAST_TIMEOUT_S),
        ]
        with _curl_url_config(url) as config_path:
            args += ["-K", str(config_path)]
            code, out, _err = _curl_command(args, QR_UNICAST_TIMEOUT_S + 5)
        if code == 28 or not out.strip():
            return {"status": "pending"}
        if code != 0:
            raise RuntimeError(f"Baidu QR login poll failed (curl exit {code})")
        parsed = parse_qr_channel(out.decode("utf-8", "replace"))
        if parsed is None or parsed["errno"] == 1:
            return {"status": "pending"}
        if parsed["errno"] not in (0, None):
            raise RuntimeError(f"Baidu QR login channel error (errno={parsed['errno']})")
        if parsed["v"]:
            bduss = self._exchange_qr_token(parsed["v"], session["sign"], session["tpl"])
            return self._finish_qr_login(bduss)
        if parsed["status"] == 1:
            return {"status": "scanned"}
        if parsed["status"] == 3:
            return {"status": "expired"}
        return {"status": "pending"}

    def _exchange_qr_token(self, token: str, sign: str, tpl: str) -> str:
        passport = passport_url(self.config)
        v3_query = urllib.parse.urlencode(
            {
                "bduss": token,
                "u": "https://tieba.baidu.com/",
                "startTime": str(c.now_ms()),
                "channel_id": sign,
                "tpl": tpl,
            }
        )
        _code, out, _err = _passport_get(
            f"{passport}/v3/login/main/qrbdusslogin?{v3_query}",
            max_time=25,
            include_headers=True,
        )
        first = parse_qr_exchange(out.decode("utf-8", "replace"))
        if first["bduss"]:
            return first["bduss"]
        v2_query = urllib.parse.urlencode(
            {
                "bdusstoken": token,
                "tpl": tpl,
                "u": "https://tieba.baidu.com/",
                "startTime": str(c.now_ms()),
                "channel_id": sign,
                "v": token,
            }
        )
        _code2, out2, _err2 = _passport_get(
            f"{passport}/v2/api/bdusslogin?{v2_query}",
            max_time=25,
            include_headers=True,
        )
        second = parse_qr_exchange(out2.decode("utf-8", "replace"))
        if second["bduss"]:
            return second["bduss"]
        detail = second.get("msg") or first.get("msg") or "response did not include Set-Cookie: BDUSS"
        raise RuntimeError(f"Baidu QR login could not exchange BDUSS: {detail}")

    def _finish_qr_login(self, bduss: str) -> dict[str, Any]:
        value = normalize_bduss(bduss)
        credential: dict[str, Any] = {"bduss": value, "saved_at": time.time()}
        c.write_channel_credential(self.pdir, self.account, credential)
        uid = ""
        try:
            info = self.self_info(force=True)
        except Exception:  # noqa: BLE001
            info = None
        if isinstance(info, dict) and info.get("id"):
            uid = str(info["id"])
            credential["uid"] = uid
            credential["name"] = str(info.get("nameShow") or info.get("name") or "")
            c.write_channel_credential(self.pdir, self.account, credential)
        result: dict[str, Any] = {"status": "done"}
        if uid:
            result["uid"] = uid
        return result
