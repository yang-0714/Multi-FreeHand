"""Fanqie novel website and account clients.

Ported from the MIT-licensed fysh1010/mcp-server-fanqie core.mjs/app.mjs/accounts.mjs.
Public queries and personal account calls go directly to the official Fanqie endpoints;
no external API service is used.
"""
from __future__ import annotations

import base64
import http.client
import json
import os
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from fanqie_font import decrypt_text
from fanqie_sign import sign_request

MAX_BYTES = 8_000_000
ORIGIN = "https://fanqienovel.com"
SEARCH_ORIGINS = (ORIGIN, "https://novel.snssdk.com", "https://reading.snssdk.com")
USER_AGENT = "Mozilla/5.0"
APP_UA = "com.dragon.read"


class ApiError(Exception):
    def __init__(self, code: int, message: str, kind: str = "API_ERROR", retry_after: int | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.kind = kind
        self.retry_after = retry_after

    def public_message(self) -> str:
        suffix = f" (retry_after={self.retry_after}s)" if self.retry_after is not None else ""
        return f"{self.message}{suffix}"

    def __str__(self) -> str:
        return self.public_message()


@dataclass
class Response:
    status: int
    headers: list[tuple[str, str]] = field(default_factory=list)
    body: bytes = b""

    def header(self, name: str) -> str | None:
        lower = name.lower()
        for key, value in self.headers:
            if key.lower() == lower:
                return value
        return None

    def headers_all(self, name: str) -> list[str]:
        lower = name.lower()
        return [value for key, value in self.headers if key.lower() == lower]

    def json(self) -> Any:
        return json.loads(self.body.decode("utf-8", "replace"))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: N802
        return None


def _connect_any(
    address: tuple[str, int],
    timeout: float | None = socket._GLOBAL_DEFAULT_TIMEOUT,
    source_address: tuple[str, int] | None = None,
) -> socket.socket:
    """Connect with IPv6 first; some ABox egresses blackhole IPv4 while IPv6 works."""
    host, port = address
    if timeout is socket._GLOBAL_DEFAULT_TIMEOUT:
        timeout = socket.getdefaulttimeout()
    deadline = None if timeout is None else time.monotonic() + timeout
    infos = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
    infos.sort(key=lambda info: 0 if info[0] == socket.AF_INET6 else 1)
    errors: list[OSError] = []
    for family, socktype, proto, _, sockaddr in infos:
        sock: socket.socket | None = None
        try:
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                raise TimeoutError("timed out")
            attempt_timeout = remaining if remaining is not None else timeout
            if family == socket.AF_INET6 and (attempt_timeout is None or attempt_timeout > 2.0):
                attempt_timeout = 2.0
            sock = socket.socket(family, socktype, proto)
            sock.settimeout(attempt_timeout)
            if source_address:
                sock.bind(source_address)
            sock.connect(sockaddr)
            sock.settimeout(timeout)
            return sock
        except OSError as exc:
            errors.append(exc)
            if sock is not None:
                sock.close()
    if errors:
        raise errors[-1]
    raise OSError("getaddrinfo returns an empty list")


class _FastHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)
        self._create_connection = _connect_any


class _FastHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):  # noqa: N802
        if hasattr(self, "_check_hostname"):
            return self.do_open(_FastHTTPSConnection, req, context=self._context,
                                check_hostname=self._check_hostname)
        return self.do_open(_FastHTTPSConnection, req, context=self._context)


def default_fetch(
    method: str,
    url: str,
    headers: dict[str, str],
    body: bytes | None,
    timeout: float,
) -> Response:
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    opener = urllib.request.build_opener(_NoRedirect, _FastHTTPSHandler())
    try:
        raw = opener.open(request, timeout=timeout)
    except urllib.error.HTTPError as exc:
        raw = exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ApiError(502, f"无法连接番茄官网或响应传输中断、超时: {exc}", "UPSTREAM_UNAVAILABLE") from None
    try:
        status = int(getattr(raw, "status", None) or raw.getcode() or 0)
        message = getattr(raw, "headers", None)
        items: list[tuple[str, str]] = []
        if message is not None:
            if hasattr(message, "raw_items"):
                items = [(k, v) for k, v in message.raw_items()]
            else:
                items = [(k, v) for k, v in message.items()]
        length = raw.headers.get("content-length") if raw.headers is not None else None
        if length and length.isdigit() and int(length) > MAX_BYTES:
            raise ApiError(502, "官网响应过大", "UPSTREAM_FORMAT")
        data = raw.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            raise ApiError(502, "官网响应过大", "UPSTREAM_FORMAT")
        return Response(status, items, data)
    finally:
        try:
            raw.close()
        except Exception:  # noqa: BLE001
            pass


def yes(value: Any) -> bool:
    return value is True or value == 1 or value == "1"


def cursor_value(value: Any) -> str | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str) or len(value) > 4096 or "\r" in value or "\n" in value:
        raise ApiError(400, "cursor 参数不合法", "INVALID_ARGUMENT")
    return value


def fanqie_id(value: Any, name: str = "ID") -> str:
    if isinstance(value, bool):
        raise ApiError(400, f"{name}必须是数字字符串", "INVALID_ARGUMENT")
    text = str(value) if value is not None else ""
    if not re.fullmatch(r"\d{1,24}", text):
        raise ApiError(400, f"{name}必须是数字字符串", "INVALID_ARGUMENT")
    return text


def integer_arg(value: Any, fallback: int | None, minimum: int, maximum: int) -> int | None:
    if value is None or value == "":
        return fallback
    if isinstance(value, bool):
        raise ApiError(400, f"数字参数必须在 {minimum}~{maximum} 之间", "INVALID_ARGUMENT")
    if isinstance(value, float):
        if not value.is_integer():
            raise ApiError(400, f"数字参数必须在 {minimum}~{maximum} 之间", "INVALID_ARGUMENT")
        number = int(value)
    elif isinstance(value, int):
        number = value
    elif isinstance(value, str) and re.fullmatch(r"-?\d+", value.strip()):
        number = int(value.strip())
    else:
        raise ApiError(400, f"数字参数必须在 {minimum}~{maximum} 之间", "INVALID_ARGUMENT")
    if number < minimum or number > maximum:
        raise ApiError(400, f"数字参数必须在 {minimum}~{maximum} 之间", "INVALID_ARGUMENT")
    return number


def initial_state(page: str) -> Any:
    marker = "window.__INITIAL_STATE__="
    start = page.find(marker)
    if start < 0:
        raise ApiError(502, "官网未返回页面数据，可能需要验证或页面已改版", "UPSTREAM_FORMAT")
    text = page[start + len(marker):].lstrip()
    try:
        value, _ = json.JSONDecoder().raw_decode(text)
    except (ValueError, RecursionError):
        raise ApiError(502, "官网页面数据不是有效 JSON", "UPSTREAM_FORMAT") from None
    if not isinstance(value, (dict, list)):
        raise ApiError(502, "官网页面数据不是有效 JSON", "UPSTREAM_FORMAT")
    return value


def plain_text(raw_html: str) -> str:
    text = re.sub(r"<script\b[^>]*>[\s\S]*?</script>", "", raw_html, flags=re.I)
    text = re.sub(r"<style\b[^>]*>[\s\S]*?</style>", "", text, flags=re.I)
    text = re.sub(r"</(?:p|div)>|<br\s*/?\s*>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]*>", "", text)
    text = re.sub(
        r"&#(x[\da-f]+|\d+);",
        lambda m: chr(int(m.group(1)[1:], 16) if m.group(1)[0].lower() == "x" else int(m.group(1)))
        if 0 < (int(m.group(1)[1:], 16) if m.group(1)[0].lower() == "x" else int(m.group(1))) <= 0x10FFFF
        else "",
        text,
        flags=re.I,
    )
    for entity, char in (("&nbsp;", " "), ("&lt;", "<"), ("&gt;", ">"), ("&quot;", '"'),
                         ("&apos;", "'"), ("&amp;", "&")):
        text = text.replace(entity, char)
    return text.strip()


def app_query(extra: dict[str, Any] | None = None) -> str:
    params = {
        "iid": os.environ.get("FANQIE_INSTALL_ID") or "2187355326270644",
        "device_id": os.environ.get("FANQIE_DEVICE_ID") or "2187355326004404",
        "ac": "wifi", "channel": "43536163a", "aid": "1967",
        "app_name": "novelapp", "version_code": "70132", "version_name": "7.0.1.32",
        "device_platform": "android", "os": "android", "ssmix": "a", "os_version": "10",
        "device_type": "P30", "device_brand": "realme", "update_version_code": "70132",
        "manifest_version_code": "70132", "pv_player": "70132",
    }
    if extra:
        params.update({key: str(value) for key, value in extra.items() if value is not None})
    return urllib.parse.urlencode(params)


def _retry_after(value: str | None) -> int | None:
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return int(value)
    try:
        from email.utils import parsedate_to_datetime
        when = parsedate_to_datetime(value)
        return max(0, int((when.timestamp() - time.time()) + 0.999))
    except (TypeError, ValueError, OverflowError):
        return None


def search_results(tab: dict[str, Any], tab_type: int, offset: int) -> dict[str, Any]:
    cells = tab.get("data") if isinstance(tab.get("data"), list) else []
    results: list[dict[str, Any]] = []
    for cell in cells:
        if not isinstance(cell, dict):
            continue
        records = cell.get("video_data") if tab_type == 11 else cell.get("book_data")
        for record in records if isinstance(records, list) else []:
            if not isinstance(record, dict):
                continue
            book_id = record.get("book_id") or record.get("series_id") or cell.get("book_id") or ""
            results.append({
                **record,
                "book_id": str(book_id),
                "book_name": record.get("book_name") or record.get("title") or "",
                "content_type": tab_type,
                "upstream_use_recommend": cell.get("use_recommend"),
            })
    passback = tab.get("passback", tab.get("next_offset"))
    return {
        "results": results, "tab_type": tab_type, "offset": offset,
        "next_offset": passback, "cursor": str("" if passback is None else passback),
        "has_more": yes(tab.get("has_more")), "source": "official_app_search",
        "scope": "official_search_results", "local_index": False,
        "warning": "官方分类搜索可能混入推荐，请核对标题与作者；upstream_use_recommend为官方原始标记。",
    }


def comment_results(data: dict[str, Any], book_id: str, offset: int) -> dict[str, Any]:
    rows = data.get("data_list") if isinstance(data.get("data_list"), list) else []
    comments: list[dict[str, Any]] = []
    for row in rows:
        comment = row.get("comment") if isinstance(row, dict) else None
        if not isinstance(comment, dict) or not comment.get("comment_id"):
            continue
        common = comment.get("common") if isinstance(comment.get("common"), dict) else {}
        text = (common.get("content") or {}).get("text") if isinstance(common.get("content"), dict) else ""
        text = text if isinstance(text, str) else ""
        user = common.get("user_info") if isinstance(common.get("user_info"), dict) else {}
        base = user.get("base_info") if isinstance(user.get("base_info"), dict) else {}
        expand = comment.get("expand") if isinstance(comment.get("expand"), dict) else {}
        stat = comment.get("stat") if isinstance(comment.get("stat"), dict) else {}
        comments.append({
            "comment_id": str(comment.get("comment_id")),
            "text": text, "content": text,
            "images": (common.get("content") or {}).get("image_data_list") or []
            if isinstance(common.get("content"), dict) else [],
            "create_time": common.get("create_timestamp"),
            "user_name": base.get("user_name") or "",
            "score": expand.get("score"),
            "like_count": stat.get("digg_count") or 0,
            "reply_count": stat.get("reply_count") or 0,
        })
    info = data.get("common_list_info") if isinstance(data.get("common_list_info"), dict) else {}
    return {
        "book_id": book_id, "comments": comments, "returned": len(comments),
        "total": info.get("total"), "cursor": str(info.get("cursor") or ""),
        "has_more": yes(info.get("has_more")), "offset": offset,
        "source": "official_book_comments", "scope": "book_reviews", "client_truncated": False,
    }


class WebsiteClient:
    def __init__(
        self,
        *,
        fetcher: Callable[[str, str, dict[str, str], bytes | None, float], Response] | None = None,
        request_interval_s: float = 0.5,
        cache_ttl_s: float = 300.0,
    ) -> None:
        self.fetcher = fetcher or default_fetch
        self.request_interval_s = request_interval_s
        self.cache_ttl_s = cache_ttl_s
        self.cache: dict[tuple[Any, ...], tuple[float, Any]] = {}
        self.cooldowns: dict[str, float] = {}
        self.last_request = 0.0

    def _fetch(self, method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float) -> Response:
        return self.fetcher(method, url, headers, body, timeout)

    def request(
        self,
        path: str,
        json_mode: bool = False,
        origin: str = ORIGIN,
        *,
        body: str | None = None,
        whole: bool = False,
        signed: bool = False,
    ) -> Any:
        if origin not in SEARCH_ORIGINS:
            raise ApiError(400, "不允许的上游站点", "INVALID_ORIGIN")
        key = (origin, path, json_mode, body, bool(whole), bool(signed))
        hit = self.cache.get(key)
        if hit and hit[0] > time.monotonic():
            return hit[1]
        deadline = self.cooldowns.get(origin, 0.0)
        remaining = int(max(0.0, deadline - time.monotonic()) + 0.999)
        if remaining > 0:
            raise ApiError(429, "官网正在限流，请按 retry_after 秒数稍后再试", "UPSTREAM_RATE_LIMIT", remaining)
        text = ""
        for attempt in range(2):
            wait = max(0.0, self.request_interval_s - (time.monotonic() - self.last_request))
            if wait > 0:
                time.sleep(wait)
            self.last_request = time.monotonic()
            url = f"{origin}{path}"
            headers = {"User-Agent": USER_AGENT if origin == ORIGIN else APP_UA,
                       "Referer": "https://fanqienovel.com/"}
            raw_body = body.encode("utf-8") if body is not None else None
            if signed:
                headers.update(sign_request(url, raw_body or b""))
            if raw_body is not None:
                headers["Content-Type"] = "application/json; charset=utf-8"
            try:
                response = self._fetch("POST" if raw_body is not None else "GET", url, headers, raw_body, 15.0)
            except ApiError as exc:
                if exc.kind in ("UPSTREAM_FORMAT",):
                    raise
                if attempt == 0:
                    continue
                if exc.kind == "UPSTREAM_UNAVAILABLE":
                    raise
                raise
            except Exception:  # noqa: BLE001
                if attempt == 0:
                    continue
                raise ApiError(502, "无法连接番茄官网或响应传输中断、超时", "UPSTREAM_UNAVAILABLE") from None
            if response.status != 200:
                wait_s = _retry_after(response.header("retry-after"))
                if response.status == 429:
                    error = ApiError(429, "官网正在限流，请按 retry_after 秒数稍后再试", "UPSTREAM_RATE_LIMIT",
                                     wait_s if wait_s is not None else 30)
                    self.cooldowns[origin] = time.monotonic() + error.retry_after
                    raise error
                if attempt == 0 and response.status in (502, 503, 504) and (wait_s or 0) <= 2:
                    if wait_s:
                        time.sleep(wait_s)
                    continue
                code = 404 if response.status == 404 else 403 if response.status == 403 else 502
                kind = "UPSTREAM_ACCESS_DENIED" if response.status == 403 else "UPSTREAM_HTTP"
                raise ApiError(code, f"官网返回 HTTP {response.status}", kind, wait_s)
            text = response.body.decode("utf-8", "replace")
            break
        value: Any = text
        if json_mode:
            try:
                value = json.loads(text)
            except ValueError:
                raise ApiError(
                    502,
                    "官方App接口返回空响应，匿名设备可能失效；可配置 FANQIE_DEVICE_ID 与 FANQIE_INSTALL_ID"
                    if signed and not text else "官网返回了验证页面或非 JSON 数据",
                    "UPSTREAM_VERIFICATION",
                ) from None
            if not isinstance(value, dict) or "code" not in value:
                raise ApiError(502, "官网 JSON 结构变化", "UPSTREAM_FORMAT")
            if value.get("code") != 0:
                raise ApiError(502, f"官网接口失败：{value.get('message') or value.get('code')}", "UPSTREAM_ERROR")
            value = value if whole else value.get("data")
        if len(self.cache) >= 100:
            self.cache.pop(next(iter(self.cache)))
        self.cache[key] = (time.monotonic() + self.cache_ttl_s, value)
        return value

    def detail(self, book_id: Any) -> dict[str, Any]:
        page_html = self.request(f"/page/{fanqie_id(book_id, 'book_id')}")
        state = initial_state(page_html)
        page = state.get("page") if isinstance(state, dict) else None
        if not isinstance(page, dict) or not page.get("bookId"):
            raise ApiError(404, "书籍不存在或网页不可见", "NOT_FOUND")
        return {
            "book_id": str(page.get("bookId")), "book_name": page.get("bookName"),
            "author": page.get("authorName") or page.get("author"),
            "abstract": page.get("abstract"), "cover": page.get("thumbUrl") or page.get("thumbUri"),
            "word_count": page.get("wordNumber"), "creation_status": page.get("creationStatus"),
            "chapter_count": page.get("chapterTotal"),
            "latest_chapter_id": page.get("lastChapterItemId"),
            "latest_chapter_title": page.get("lastChapterTitle"),
            "source": "fanqienovel.com",
        }

    def directory(self, book_id: Any, simple: bool = False) -> dict[str, Any]:
        book = fanqie_id(book_id, "book_id")
        data = self.request(f"/api/reader/directory/detail?bookId={book}", True)
        volumes = data.get("chapterListWithVolume") if isinstance(data, dict) else None
        if not isinstance(volumes, list):
            raise ApiError(502, "官网目录格式变化", "UPSTREAM_FORMAT")
        chapters: list[dict[str, Any]] = []
        names = data.get("volumeNameList")
        for index, volume in enumerate(volumes):
            for chapter in volume if isinstance(volume, list) else []:
                if not isinstance(chapter, dict):
                    continue
                item: dict[str, Any] = {"item_id": str(chapter.get("itemId")), "title": chapter.get("title")}
                if not simple:
                    item = {
                        "volume": (names[index] if isinstance(names, list) and index < len(names) else "") or "",
                        "order": chapter.get("order"),
                        "word_count": chapter.get("wordNumber"),
                        **item,
                    }
                chapters.append(item)
        result: dict[str, Any] = {"book_id": book, "total": len(chapters), "chapters": chapters}
        if not simple:
            result["volume_names"] = names
        return result

    def chapter(self, item_id: Any, raw: bool = False) -> dict[str, Any]:
        page_html = self.request(f"/reader/{fanqie_id(item_id, 'item_id')}")
        state = initial_state(page_html)
        reader = state.get("reader") if isinstance(state, dict) else None
        chapter = reader.get("chapterData") if isinstance(reader, dict) else None
        if not isinstance(chapter, dict) or not chapter.get("itemId"):
            raise ApiError(404, "章节不存在或网页不可见", "NOT_FOUND")
        if chapter.get("isChapterLock") or chapter.get("needPay"):
            raise ApiError(403, "此章节需要官方授权或登录，当前服务无法读取", "ACCESS_REQUIRED")
        common = state.get("common") if isinstance(state, dict) else {}
        match = re.search(r"font-family:([^;]+)", (common.get("css") if isinstance(common, dict) else "") or "")
        font_id = match.group(1) if match else None
        encrypted = plain_text(chapter.get("content") or "")
        if not encrypted:
            raise ApiError(502, "官网未提供正文", "EMPTY_CONTENT")
        if re.search(r"[\uE000-\uF8FF]", encrypted) and font_id != "DNMrHsV173Pd4pgy":
            raise ApiError(502, f"尚不支持官网字体 {font_id or 'unknown'}", "FONT_CHANGED")
        content = decrypt_text(encrypted)
        if re.search(r"[\uE000-\uF8FF]", content):
            raise ApiError(502, "正文含未识别的字体字符，拒绝返回乱码", "FONT_CHANGED")
        try:
            word_count = int(chapter.get("chapterWordNumber"))
        except (TypeError, ValueError):
            word_count = chapter.get("chapterWordNumber")
        result = {
            "item_id": str(chapter.get("itemId")), "book_id": str(chapter.get("bookId")),
            "title": chapter.get("title"), "content": content, "word_count": word_count,
            "previous_item_id": chapter.get("preItemId"), "next_item_id": chapter.get("nextItemId"),
            "source": "fanqienovel.com", "completeness": "website_visible_content",
        }
        if raw:
            result.update({"raw": chapter, "font_id": font_id})
        return result

    def search(self, key: Any, tab_type: int = 3, offset: int = 0, cursor: Any = None) -> dict[str, Any]:
        if not isinstance(key, str) or not key.strip() or len(key) > 100:
            raise ApiError(400, "key 不能为空且最多 100 字符", "INVALID_ARGUMENT")
        if tab_type not in (2, 3, 8, 11):
            raise ApiError(400, "tab_type 支持3小说、2听书、8漫画、11短剧", "INVALID_ARGUMENT")
        cursor = cursor_value(cursor)
        if tab_type != 3:
            return self.app_search(key.strip(), tab_type, offset, cursor)
        if cursor is not None:
            raise ApiError(400, "小说搜索使用 offset，分类搜索才使用 cursor", "INVALID_ARGUMENT")
        try:
            params = urllib.parse.urlencode({"aid": "1967", "q": key.strip(), "offset": str(offset)})
            data = self.request(f"/api/novel/channel/homepage/search/search/v1/?{params}", True,
                                "https://novel.snssdk.com")
            if not isinstance(data, dict) or not isinstance(data.get("ret_data"), list):
                raise ApiError(502, "官方搜索结果格式变化", "UPSTREAM_FORMAT")
            results = []
            for book in data["ret_data"]:
                if isinstance(book, dict):
                    results.append({**book, "book_name": book.get("book_name") or book.get("title")})
            next_offset = data.get("offset")
            return {
                "results": results, "offset": offset, "next_offset": next_offset,
                "has_more": yes(data.get("has_more")), "source": "official_search",
                "scope": "official_search_results", "local_index": False,
            }
        except ApiError as exc:
            if exc.code not in (404, 502):
                raise
        params = urllib.parse.urlencode({
            "query_word": key, "page_count": "10", "page_index": str(offset // 10),
            "query_type": "0", "filter": "",
        })
        try:
            data = self.request(f"/api/author/search/search_book/v1?{params}", True)
            if not isinstance(data, dict) or not isinstance(data.get("search_book_data_list"), list):
                raise ApiError(502, "搜索结果格式变化", "UPSTREAM_FORMAT")
            return {
                "results": data["search_book_data_list"], "total": data.get("total_count"),
                "offset": offset, "source": "website_api",
            }
        except ApiError as exc:
            if exc.code not in (404, 502):
                raise
            raise ApiError(502, "官网搜索不可用，未接入本地索引", "UPSTREAM_UNAVAILABLE") from None

    def app_search(self, key: str, tab_type: int, offset: int, cursor: str | None) -> dict[str, Any]:
        params = app_query({
            "query": key, "passback": cursor if cursor is not None else str(offset),
            "selected_items": "", "tab_type": str(tab_type),
        })
        response = self.request(f"/reading/bookapi/search/tab/v?{params}", True,
                                "https://reading.snssdk.com", signed=True, whole=True)
        tabs = response.get("search_tabs") if isinstance(response, dict) else None
        tab = next((item for item in tabs if isinstance(item, dict)
                    and str(item.get("tab_type")) == str(tab_type)), None) \
            if isinstance(tabs, list) else None
        if tab is None or not isinstance(tab.get("data"), list):
            raise ApiError(502, "官方分类搜索结构变化", "UPSTREAM_FORMAT")
        return search_results(tab, tab_type, offset)

    def comments(self, book_id: Any, count: int = 20, offset: int = 0, cursor: Any = None) -> dict[str, Any]:
        book = fanqie_id(book_id, "book_id")
        cursor = cursor_value(cursor)
        result_offset = offset
        if cursor:
            try:
                parsed = json.loads(cursor)
                if isinstance(parsed, dict) and isinstance(parsed.get("offset"), int) and parsed["offset"] >= 0:
                    result_offset = parsed["offset"]
            except ValueError:
                pass
        body: dict[str, Any] = {
            "business_param": {"book_id": book, "need_count": True, "fold_type": 1},
            "comment_source": 1, "comment_type": 2, "count": count, "group_id": book,
            "group_type": 1, "server_channel": 5, "sort": 1,
        }
        if cursor:
            body["cursor"] = cursor
        elif offset:
            body["cursor"] = json.dumps({"offset": offset}, separators=(",", ":"))
        data = self.request(
            f"/novel/commentapi/comment/list/{book}/v1?{app_query()}", True,
            "https://reading.snssdk.com",
            body=json.dumps(body, ensure_ascii=False, separators=(",", ":")),
            signed=True,
        )
        if not isinstance(data, dict) or not isinstance(data.get("data_list"), list) \
                or not isinstance(data.get("common_list_info"), dict):
            raise ApiError(502, "官方评论结构变化", "UPSTREAM_FORMAT")
        return comment_results(data, book, result_offset)


# ---- personal account client --------------------------------------------------------------------------------------- #
LOGIN_PAGE = ORIGIN + "/main/writer/login"
PASSPORT = {
    "passport_jssdk_version": "3.0.16", "passport_jssdk_type": "normal",
    "aid": "2503", "language": "zh", "account_sdk_source": "web",
}
PROFILE_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,31}$")
RESERVED_PROFILES = {"con", "prn", "aux", "nul", "com1", "com2", "com3", "com4", "com5", "com6", "com7", "com8", "com9",
                     "lpt1", "lpt2", "lpt3", "lpt4", "lpt5", "lpt6", "lpt7", "lpt8", "lpt9"}


def profile_name(value: Any) -> str:
    if not isinstance(value, str) or not PROFILE_RE.fullmatch(value) or value.lower() in RESERVED_PROFILES:
        raise ApiError(400, "account 使用1~32位字母、数字、下划线或连字符", "INVALID_ARGUMENT")
    return value


def account_json(text: str) -> Any:
    """Parse JSON while keeping integers outside the JS safe range as strings."""
    def parse_int(raw: str) -> Any:
        number = int(raw)
        return raw if abs(number) > 9007199254740991 else number
    return json.loads(text, parse_int=parse_int)


class AccountStore:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def path(self, account: str) -> Path:
        profile_name(account)
        return self.root / f"{account}.json"

    @staticmethod
    def _with_cookies(value: dict[str, Any]) -> dict[str, Any]:
        """Keep channel credential (`sessionid`) and cookie map in sync."""
        cookies = value.get("cookies")
        if isinstance(cookies, dict):
            sessionid = cookies.get("sessionid")
            if isinstance(sessionid, str) and sessionid and value.get("sessionid") != sessionid:
                return {**value, "sessionid": sessionid}
            return value
        sessionid = value.get("sessionid")
        if isinstance(sessionid, str) and sessionid:
            return {**value, "cookies": {"sessionid": sessionid}}
        return value

    def read(self, account: str) -> dict[str, Any]:
        path = self.path(account)
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            raise ApiError(500, f"无法读取本机账号文件: {exc}", "ACCOUNT_STORAGE_ERROR") from None
        return self._with_cookies(value if isinstance(value, dict) else {})

    def write(self, account: str, value: dict[str, Any]) -> None:
        value = self._with_cookies(value)
        path = self.path(account)
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(value, handle, ensure_ascii=False)
            os.replace(tmp, path)
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass


def _bookmark_query(extra: dict[str, str]) -> str:
    params = {"aid": "1967", "iid": "0", "version_code": "74132", **extra}
    return urllib.parse.urlencode(params)


class AccountClient:
    def __init__(
        self,
        store: AccountStore,
        *,
        fetcher: Callable[[str, str, dict[str, str], bytes | None, float], Response] | None = None,
        request_interval_s: float = 0.5,
    ) -> None:
        self.store = store
        self.fetcher = fetcher or default_fetch
        self.request_interval_s = request_interval_s
        self.last_request = 0.0
        self.poll_min_interval_s = 3.0

    def _fetch(self, method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float) -> Response:
        return self.fetcher(method, url, headers, body, timeout)

    def request(self, path: str, cookies: dict[str, str], body: Any = None) -> dict[str, Any]:
        wait = max(0.0, self.request_interval_s - (time.monotonic() - self.last_request))
        if wait > 0:
            time.sleep(wait)
        self.last_request = time.monotonic()
        return self._request_once(path, cookies, body)

    def _request_once(self, path: str, cookies: dict[str, str], body: Any) -> dict[str, Any]:
        url = urllib.parse.urljoin(ORIGIN + "/", path)
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme != "https" or parsed.netloc != "fanqienovel.com" or parsed.username or parsed.password:
            raise ApiError(502, "登录跳转超出官方站点，已停止", "ACCOUNT_REDIRECT_DENIED")
        headers = {
            "User-Agent": USER_AGENT, "Referer": LOGIN_PAGE,
            "Accept": "application/json,text/html",
            "Cookie": "; ".join(f"{key}={value}" for key, value in cookies.items()),
        }
        if cookies.get("passport_csrf_token"):
            headers["x-tt-passport-csrf-token"] = cookies["passport_csrf_token"]
        raw_body: bytes | None = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            raw_body = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        try:
            response = self._fetch("POST" if body is not None else "GET", url, headers, raw_body, 15.0)
        except ApiError as exc:
            if exc.kind == "UPSTREAM_UNAVAILABLE" or exc.code == 502:
                raise ApiError(502, "账号接口连接失败或超时", "ACCOUNT_UPSTREAM_UNAVAILABLE") from None
            raise
        except Exception:  # noqa: BLE001
            raise ApiError(502, "账号接口连接失败或超时", "ACCOUNT_UPSTREAM_UNAVAILABLE") from None
        for line in response.headers_all("set-cookie"):
            parts = [part.strip() for part in line.split(";")]
            domain = next((part[7:].lstrip(".").lower() for part in parts if part.lower().startswith("domain=")), "")
            if domain and domain != "fanqienovel.com":
                continue
            first = parts[0]
            if "=" not in first:
                continue
            name, value = first.split("=", 1)
            if not re.fullmatch(r"[a-zA-Z0-9_-]+", name) or ";" in value or "\r" in value or "\n" in value:
                continue
            if name in ("__proto__", "constructor", "prototype"):
                continue
            if any(part.lower() == "max-age=0" for part in parts) or not value:
                cookies.pop(name, None)
            else:
                cookies[name] = value
        if response.status in (401, 403):
            raise ApiError(401, "此账号未登录或登录已失效，请重新扫码登录", "ACCOUNT_LOGIN_REQUIRED")
        if response.status == 429:
            raise ApiError(429, "官方账号接口限流，请稍后重试", "UPSTREAM_RATE_LIMIT")
        if response.status >= 400:
            raise ApiError(502, f"官方账号接口返回 HTTP {response.status}", "ACCOUNT_UPSTREAM_ERROR")
        payload: Any = None
        try:
            payload = account_json(response.body.decode("utf-8", "replace"))
        except ValueError:
            payload = None
        return {"json": payload, "location": response.header("location"), "status": response.status}

    def data(self, path: str, cookies: dict[str, str], body: Any = None) -> Any:
        result = self.request(path, cookies, body)
        payload = result.get("json")
        if not isinstance(payload, dict):
            raise ApiError(502, "账号接口未返回JSON，可能需要官方验证", "ACCOUNT_UPSTREAM_FORMAT")
        if payload.get("code") != 0:
            message = str(payload.get("message") or "")
            if payload.get("code") in (-1, 101108) or re.search(r"登录|login|session", message, re.I):
                raise ApiError(401, "此账号未登录或登录已失效，请重新扫码登录", "ACCOUNT_LOGIN_REQUIRED")
            raise ApiError(502, f"账号接口未成功（code={payload.get('code', 'unknown')}）", "ACCOUNT_UPSTREAM_ERROR")
        return payload.get("data")

    def login_start(self, account: str) -> dict[str, Any]:
        profile_name(account)
        cookies: dict[str, str] = {}
        self.request(LOGIN_PAGE, cookies)
        params = urllib.parse.urlencode({**PASSPORT, "need_logo": "true", "next": LOGIN_PAGE})
        result = self.request(f"/passport/web/get_qrcode/?{params}", cookies)
        payload = result.get("json")
        data = payload.get("data") if isinstance(payload, dict) else None
        if (
            not isinstance(payload, dict) or payload.get("message") != "success"
            or not isinstance(data, dict) or not data.get("token") or not data.get("qrcode")
            or not re.fullmatch(r"[a-zA-Z0-9+/=]+", str(data.get("qrcode")))
        ):
            raise ApiError(502, "官方未提供可用登录二维码，请稍后重试", "ACCOUNT_LOGIN_UNAVAILABLE")
        login_id = uuid.uuid4().hex
        now = int(time.time() * 1000)
        try:
            expire = int(float(data.get("expire_time")) * 1000)
        except (TypeError, ValueError):
            expire = now + 300_000
        expires_at = min(expire if expire > 0 else now + 300_000, now + 300_000)
        previous = self.store.read(account)
        pending = {"login_id": login_id, "token": str(data["token"]), "cookies": cookies,
                   "expires_at": expires_at, "last_poll": 0}
        self.store.write(account, {**previous, "pending": pending})
        qr_path = self.store.root / f"{account}-{login_id}.png"
        self.store.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(qr_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(base64.b64decode(data["qrcode"]))
        copywriting = ""
        try:
            decoded = json.loads(data.get("copywriting") or "{}")
            if isinstance(decoded, dict):
                copywriting = str(decoded.get("desc") or "")
        except ValueError:
            pass
        instruction = re.sub(r"\[/?(?:color[^\]]*|)\]", "", copywriting) or "请使用本人账号按官方提示扫码，并在手机上确认登录。"
        return {
            "account": account, "login_id": login_id, "key": login_id, "status": "waiting_scan",
            "expires_at": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(expires_at / 1000)) + "Z",
            "qrcode_path": str(qr_path), "qrcode": "data:image/png;base64," + str(data["qrcode"]),
            "image": "data:image/png;base64," + str(data["qrcode"]),
            "instruction": instruction, "poll_interval_seconds": 3,
        }

    def login_poll(self, account: str, login_id: Any) -> dict[str, Any]:
        profile_name(account)
        state = self.store.read(account)
        pending = state.get("pending") if isinstance(state.get("pending"), dict) else None
        if not pending or pending.get("login_id") != login_id:
            raise ApiError(404, "登录请求不存在、已完成或已被替换", "ACCOUNT_LOGIN_NOT_FOUND")
        now = int(time.time() * 1000)
        if now >= int(pending.get("expires_at") or 0):
            state.pop("pending", None)
            self.store.write(account, state)
            return {"account": account, "status": "expired"}
        if now - int(pending.get("last_poll") or 0) < int(self.poll_min_interval_s * 1000):
            return {"account": account, "status": "waiting", "poll_interval_seconds": 3}
        pending["last_poll"] = now
        cookies = pending.setdefault("cookies", {})
        params = urllib.parse.urlencode({**PASSPORT, "token": pending.get("token"), "next": "/"})
        response = self.request(f"/passport/web/check_qrconnect/?{params}", cookies)
        payload = response.get("json")
        status = None
        if isinstance(payload, dict) and isinstance(payload.get("data"), dict):
            status = payload["data"].get("status")
            redirect = response.get("location") or payload["data"].get("redirect_url")
        else:
            redirect = response.get("location")
        for _ in range(5):
            if cookies.get("sessionid") or not redirect:
                break
            response = self.request(str(redirect), cookies)
            redirect = response.get("location")
        latest = self.store.read(account)
        if (latest.get("pending") or {}).get("login_id") != login_id:
            raise ApiError(409, "登录请求已被替换", "ACCOUNT_LOGIN_REPLACED")
        if cookies.get("sessionid"):
            progress = self.data("/api/reader/book/progress", cookies)
            if not isinstance(progress, list):
                raise ApiError(502, "阅读进度格式变化，未保存登录凭据", "ACCOUNT_UPSTREAM_FORMAT")
            self.store.write(account, {
                "cookies": cookies,
                "connected_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            })
            return {"account": account, "status": "connected", "progress_records": len(progress)}
        if status in ("expired", "cancelled", "canceled"):
            state.pop("pending", None)
        state["pending"] = pending
        self.store.write(account, state)
        normalized = status if status in ("expired", "cancelled", "canceled", "scanned", "confirming", "confirm") \
            else "waiting_scan"
        return {"account": account, "status": normalized, "poll_interval_seconds": 3}

    def _authenticated(self, account: str, action: Callable[[dict[str, str]], Any]) -> Any:
        state = self.store.read(account)
        cookies = state.get("cookies") if isinstance(state.get("cookies"), dict) else {}
        if not cookies.get("sessionid"):
            raise ApiError(401, "此账号未登录或登录已失效，请重新扫码登录", "ACCOUNT_LOGIN_REQUIRED")
        return action(cookies)

    def status(self, account: str) -> dict[str, Any]:
        state = self.store.read(account)
        cookies = state.get("cookies") if isinstance(state.get("cookies"), dict) else {}
        if not cookies.get("sessionid"):
            return {"account": account, "status": "disconnected", "highlights_supported": True}
        try:
            def check(cookie_map: dict[str, str]) -> bool:
                progress = self.data("/api/reader/book/progress", cookie_map)
                if not isinstance(progress, list):
                    raise ApiError(502, "官方阅读进度格式变化", "ACCOUNT_UPSTREAM_FORMAT")
                return True
            self._authenticated(account, check)
            return {"account": account, "status": "connected", "connected_at": state.get("connected_at"),
                    "highlights_supported": True}
        except ApiError as exc:
            if exc.kind == "ACCOUNT_LOGIN_REQUIRED":
                return {"account": account, "status": "expired", "highlights_supported": True}
            raise

    def logout(self, account: str) -> dict[str, Any]:
        profile_name(account)
        self.store.write(account, {})
        return {"account": account, "status": "disconnected", "scope": "local_credentials_only"}

    def _details(self, cookies: dict[str, str], books: list[dict[str, str]]) -> dict[str, dict[str, Any]]:
        details: dict[str, dict[str, Any]] = {}
        for index in range(0, len(books), 20):
            data = self.data("/api/bookshelf/multidetail", cookies, {"books": books[index:index + 20]})
            rows = data.get("detail_list") if isinstance(data, dict) else None
            if not isinstance(rows, list):
                raise ApiError(502, "书架详情格式变化", "ACCOUNT_UPSTREAM_FORMAT")
            for row in rows:
                if isinstance(row, dict):
                    details[str(row.get("book_id"))] = row
        return details

    def progress(self, account: str, book_id: Any = None, offset: int = 0, limit: int = 20) -> dict[str, Any]:
        profile_name(account)
        wanted = fanqie_id(book_id, "book_id") if book_id else None
        offset = integer_arg(offset, 0, 0, 100000)
        limit = integer_arg(limit, 20, 1, 100)

        def run(cookies: dict[str, str]) -> dict[str, Any]:
            data = self.data("/api/reader/book/progress", cookies)
            if not isinstance(data, list):
                raise ApiError(502, "官方阅读进度格式变化", "ACCOUNT_UPSTREAM_FORMAT")
            filtered = [row for row in data if isinstance(row, dict) and (not wanted or str(row.get("book_id")) == wanted)]
            selected = filtered[offset:offset + limit]
            details = self._details(cookies, [
                {"book_id": str(row.get("book_id")), "item_id": str(row.get("item_id") or "0")} for row in selected
            ])
            records = []
            for row in selected:
                book = str(row.get("book_id"))
                detail = details.get(book) or {}
                records.append({
                    "book_id": book, "item_id": None if row.get("item_id") is None else str(row.get("item_id")),
                    "book_name": detail.get("book_name"), "current_chapter_title": detail.get("title"),
                    "chapter_order": detail.get("real_chapter_order", detail.get("order")),
                    "chapter_index": row.get("index"), "read_progress": row.get("read_progress"),
                    "read_timestamp": row.get("read_timestamp"),
                })
            has_more = offset + len(records) < len(filtered)
            return {
                "account": account, "records": records, "total": len(filtered), "offset": offset,
                "limit": limit, "has_more": has_more, "next_offset": offset + len(records) if has_more else None,
                "returned": len(records), "source": "official_account_progress",
                "scope": "upstream_available_records", "progress_unit": "upstream_unspecified",
            }
        return self._authenticated(account, run)

    def bookshelf(self, account: str, offset: int = 0, limit: int = 20) -> dict[str, Any]:
        profile_name(account)
        offset = integer_arg(offset, 0, 0, 100000)
        limit = integer_arg(limit, 20, 1, 100)

        def run(cookies: dict[str, str]) -> dict[str, Any]:
            progress = self.data("/api/reader/book/progress", cookies)
            if not isinstance(progress, list):
                raise ApiError(502, "官方阅读进度格式变化", "ACCOUNT_UPSTREAM_FORMAT")
            shelf = self.data(
                "/reading/bookapi/bookshelf/info/v:version/?aid=1967&iid=0&version_code=57700&update_version_code=57700",
                cookies,
            )
            rows = shelf.get("book_shelf_info") or shelf.get("bookShelfInfo") or shelf if isinstance(shelf, dict) else shelf
            if not isinstance(rows, list):
                raise ApiError(502, "官方书架格式变化", "ACCOUNT_UPSTREAM_FORMAT")
            positions = {str(row.get("book_id")): row for row in progress if isinstance(row, dict)}
            selected = rows[offset:offset + limit]
            details = self._details(cookies, [{
                "book_id": str(row.get("book_id")),
                "item_id": str((positions.get(str(row.get("book_id"))) or {}).get("item_id") or "0"),
            } for row in selected if isinstance(row, dict)])
            books = []
            for row in selected:
                if not isinstance(row, dict):
                    continue
                book = str(row.get("book_id"))
                detail = details.get(book)
                position = positions.get(book)
                books.append({
                    "book_id": book, "book_name": detail.get("book_name") if detail else None,
                    "author": detail.get("author") if detail else None,
                    "chapter_count": (detail.get("serial_count") or detail.get("chapter_number")
                                      or detail.get("chapter_count")) if detail else None,
                    "current_chapter_title": detail.get("title") if (position and detail) else None,
                    "chapter_order": (detail.get("real_chapter_order", detail.get("order"))
                                      if (position and detail) else None),
                    "item_id": None if not position or position.get("item_id") is None else str(position.get("item_id")),
                    "chapter_index": position.get("index") if position else None,
                    "read_progress": position.get("read_progress") if position else None,
                    "read_timestamp": position.get("read_timestamp") if position else None,
                    "add_shelf_time": row.get("add_shelf_time"), "detail_available": bool(detail),
                })
            has_more = offset + len(books) < len(rows)
            return {
                "account": account, "books": books, "total": len(rows), "offset": offset, "limit": limit,
                "returned": len(books), "has_more": has_more,
                "next_offset": offset + len(books) if has_more else None,
                "source": "official_account_bookshelf", "scope": "current_bookshelf",
            }
        return self._authenticated(account, run)

    def highlight_books(self, account: str, offset: int = 0, limit: int = 20) -> dict[str, Any]:
        profile_name(account)
        offset = integer_arg(offset, 0, 0, 100000)
        limit = integer_arg(limit, 20, 1, 100)

        def run(cookies: dict[str, str]) -> dict[str, Any]:
            data = self.data(
                "/reading/reader/bookmark/personal_list/?" + _bookmark_query({"offset": str(offset), "limit": str(limit)}),
                cookies,
            )
            rows = data.get("personal_bookmark_data") if isinstance(data, dict) else None
            if not isinstance(rows, list):
                raise ApiError(502, "个人收藏书籍列表格式变化", "ACCOUNT_UPSTREAM_FORMAT")
            books = []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                info = row.get("data") if isinstance(row.get("data"), dict) else {}
                books.append({
                    "book_id": str(info.get("book_id") or ""), "book_name": info.get("book_name"),
                    "original_book_name": info.get("original_book_name"), "author": info.get("author"),
                    "highlight_count": row.get("underline_num"), "bookmark_count": row.get("bookmark_num"),
                    "notes_count": row.get("notes_num"), "updated_at": row.get("update_time"),
                })
            has_more = yes(data.get("has_more"))
            return {
                "account": account, "books": books, "total": data.get("book_num"), "returned": len(books),
                "offset": offset, "limit": limit, "has_more": has_more,
                "next_offset": data.get("next_offset") if has_more else None,
                "source": "official_account_highlight_books", "scope": "books_with_saved_annotations",
                "notes_content_supported": False,
            }
        return self._authenticated(account, run)

    def highlights(self, account: str, book_id: Any, limit: int = 20, cursor: Any = None) -> dict[str, Any]:
        profile_name(account)
        book = fanqie_id(book_id, "book_id")
        limit = integer_arg(limit, 20, 1, 100)
        offset, next_id = 0, "0"
        if cursor:
            try:
                if not isinstance(cursor, str) or len(cursor) > 4096 or not re.fullmatch(r"[a-zA-Z0-9_-]+", cursor):
                    raise ValueError()
                padded = cursor + "=" * (-len(cursor) % 4)
                decoded = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
                if decoded.get("account") != account or decoded.get("book_id") != book or not isinstance(decoded.get("next_id"), str):
                    raise ValueError()
                offset = integer_arg(decoded.get("offset"), None, 0, 1000000)
                next_id = fanqie_id(decoded.get("next_id"), "next_id")
                if offset is None:
                    raise ValueError()
            except (ValueError, TypeError, KeyError):
                raise ApiError(400, "划线游标无效或不属于当前账号/书籍，请从首页重新读取", "INVALID_ARGUMENT") from None

        def run(cookies: dict[str, str]) -> dict[str, Any]:
            data = self.data(
                "/reading/reader/bookmark/list/?" + _bookmark_query({
                    "book_id": book, "limit": str(limit), "offset": str(offset), "next_id": next_id,
                }),
                cookies,
            )
            rows = data.get("bookmark_data") if isinstance(data, dict) else None
            if not isinstance(rows, list):
                raise ApiError(502, "个人划线列表格式变化", "ACCOUNT_UPSTREAM_FORMAT")
            if any(str(row.get("book_id")) != book for row in rows if isinstance(row, dict)):
                raise ApiError(502, "划线返回了其他书籍的数据，已停止", "ACCOUNT_UPSTREAM_FORMAT")
            highlights = []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                try:
                    form_type = int(row.get("bookmark_form_type"))
                except (TypeError, ValueError):
                    continue
                if form_type != 2:
                    continue
                info = row.get("item_info") if isinstance(row.get("item_info"), dict) else {}
                highlights.append({
                    "highlight_id": str(row.get("bookmark_id")), "book_id": book,
                    "item_id": str(row.get("item_id")),
                    "book_name": info.get("book_name"),
                    "chapter_title": info.get("title") or info.get("origin_chapter_title"),
                    "text": row.get("para_content") if isinstance(row.get("para_content"), str) else "",
                    "line_position": row.get("line_pos"), "position": row.get("position_info_v2"),
                    "modified_at": row.get("modify_time"), "is_public": row.get("is_public"),
                })
            has_more = yes(data.get("has_more"))
            next_cursor = None
            if has_more:
                next_offset = integer_arg(data.get("next_offset"), None, 0, 1000000)
                if data.get("next_id") is None or next_offset is None or (
                    next_offset <= offset and str(data.get("next_id")) == next_id
                ):
                    raise ApiError(502, "官方划线翻页标记缺失或未前进，已停止", "ACCOUNT_UPSTREAM_FORMAT")
                next_value = fanqie_id(data.get("next_id"), "next_id")
                raw_cursor = json.dumps(
                    {"account": account, "book_id": book, "offset": next_offset, "next_id": next_value},
                    separators=(",", ":"),
                ).encode("utf-8")
                next_cursor = base64.urlsafe_b64encode(raw_cursor).decode("ascii").rstrip("=")
            return {
                "account": account, "book_id": book, "highlights": highlights, "returned": len(highlights),
                "upstream_returned": len(rows), "offset": offset, "limit": limit, "has_more": has_more,
                "cursor": next_cursor, "source": "official_account_highlights", "scope": "saved_underlines",
                "client_truncated": False, "notes_content_supported": False,
            }
        return self._authenticated(account, run)

    def export_highlights(self, book_id: Any, account: str = "default", fmt: str = "markdown") -> dict[str, Any]:
        book = fanqie_id(book_id, "book_id")
        profile_name(account)
        if fmt not in ("markdown", "json"):
            raise ApiError(400, "导出格式必须是 markdown/json", "INVALID_ARGUMENT")
        rows: dict[str, dict[str, Any]] = {}
        seen: set[str] = set()
        cursor: str | None = None
        for _ in range(100):
            data = self.highlights(account, book, 100, cursor)
            for row in data["highlights"]:
                rows[row["highlight_id"]] = row
            if not data["has_more"]:
                highlights = list(rows.values())
                content = json.dumps(highlights, ensure_ascii=False, indent=2) if fmt == "json" else (
                    "# 收藏划线\n\n" + "\n\n".join(
                        f"## {row.get('chapter_title') or row['item_id']}\n\n{row['text']}\n\n"
                        f"来源：https://fanqienovel.com/reader/{row['item_id']}" for row in highlights
                    )
                )
                return {
                    "book_id": book, "complete": True, "returned": len(highlights), "format": fmt,
                    "source": "official_account_highlights", "content": content,
                }
            if not data["cursor"] or data["cursor"] in seen:
                raise ApiError(502, "划线游标未前进", "UPSTREAM_FORMAT")
            cursor = data["cursor"]
            seen.add(cursor)
        raise ApiError(422, "导出超过100页，已停止，未返回不完整结果", "UNSUPPORTED_CAPABILITY")
