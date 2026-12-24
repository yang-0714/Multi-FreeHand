#!/usr/bin/env python3
"""Fanqie novel tool plugin runtime.

Operations cover public search/detail/directory/chapter/comments, QR account login and
personal bookshelf/progress/highlights, plus local bookshelf/notes/stats/backups.
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

REPO_PLUGINS = Path(__file__).resolve().parents[2]
for _path in (str(REPO_PLUGINS), str(Path(__file__).resolve().parent)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from _shared import common as c  # noqa: E402
from fanqie_client import (  # noqa: E402
    AccountClient,
    AccountStore,
    ApiError,
    WebsiteClient,
    fanqie_id,
    integer_arg,
)
from fanqie_reading import ReadingStore, reading_action  # noqa: E402

PLUGIN = "fanqie"
PDIR = Path(__file__).resolve().parent
SEED: dict[str, Any] = c.channel_seed()

OPS = {
    "search": "搜索番茄小说/听书/漫画/短剧：args {key, tab_type?, offset?, cursor?}；tab_type 3小说、2听书、8漫画、11短剧。",
    "detail": "读取书籍详情：args {book_id}。",
    "directory": "读取书籍目录：args {book_id, simple?, query?, chapter_number?, offset?, limit?}。",
    "chapter": "读取官网可见章节正文：args {item_id, raw?}。",
    "batch": "批量读取同一本书最多20章正文：args {book_id, item_ids: [章节ID...]}。",
    "comments": "读取整本书书评：args {book_id, count?, offset?, cursor?}。",
    "capabilities": "列出可用操作及能力边界。",
    "verify": "校验番茄账号登录状态：args {account?}。",
    "login-start": "生成番茄账号扫码登录二维码：args {account?}。",
    "login-poll": "查询扫码登录状态并保存凭证：args {account?, key?/login_id?}。",
    "account-status": "查看番茄账号登录状态：args {account?}。",
    "logout": "清除本机番茄账号凭据：args {account?}。",
    "bookshelf": "读取本人官方书架：args {account?, offset?, limit?}。",
    "progress": "读取本人官方阅读进度：args {account?, book_id?, offset?, limit?}。",
    "highlight-books": "列出本人有收藏划线/书签的书：args {account?, offset?, limit?}。",
    "highlights": "读取本人收藏的划线原文：args {account?, book_id, limit?, cursor?}。",
    "export-highlights": "完整导出本人收藏划线：args {account?, book_id, format? (markdown|json)}。",
    "local-reading": "本地书架/笔记/阅读统计/备份/追更/候选找书：args {action, ...}。",
}

CAPABILITIES = {
    "mode": "direct_website",
    "public": ["search", "detail", "directory", "chapter", "batch", "comments"],
    "account": ["verify", "login-start", "login-poll", "account-status", "logout", "bookshelf", "progress",
                "highlight-books", "highlights", "export-highlights"],
    "local": ["list", "get", "save", "notes-list", "notes-add", "notes-update", "notes-delete",
              "notes-export", "stats", "activity", "backup-export", "backup-preview", "backup-restore",
              "updates-check", "recommend"],
    "limitations": [
        "正文仅包含官网可见内容；付费/锁定章节返回 ACCESS_REQUIRED。",
        "听书、漫画、短剧只提供搜索与基本元数据，不支持播放/阅读。",
        "本地书架/笔记/统计与本机凭据分开保存，不写回官方账号。",
    ],
}

SYSTEM_PROMPT = (
    "使用 `multi-freehand plugin fanqie <operation> '<JSON>'` 调用番茄小说插件，"
    "例如 `multi-freehand plugin fanqie search '{\"key\":\"书名\"}'`；"
    "运行 `multi-freehand plugin fanqie --help` 查看全部操作。"
    "公开搜索/详情/目录/章节/书评无需登录；个人书架、阅读进度和收藏划线需要用户先扫码："
    "可在 Web 的 Plugins → fanqie 账号弹窗扫码登录，或使用 `login-start` 返回二维码 "
    "`qrcode_path`/`qrcode`，用户扫码后约每 3 秒调用一次 `login-poll`（传 `key` 或 `login_id`）"
    "直到 `status` 为 `done`。"
    "本地书架、笔记、阅读统计、备份和追更使用 `local-reading`（参数带 `action`）。"
    "账号凭据保存在 `states/plugins/fanqie/accounts/`。"
)


def _website_client() -> WebsiteClient:
    return WebsiteClient()


def _account_client() -> AccountClient:
    return AccountClient(AccountStore(c.plugin_state_dir(PDIR) / "accounts"))


def _reading_store() -> ReadingStore:
    return ReadingStore(c.plugin_state_dir(PDIR) / "reading")


def _account(args: dict[str, Any]) -> str:
    account = args.get("account") or "default"
    if not isinstance(account, str) or not account.strip():
        raise ApiError(400, "account 无效", "INVALID_ARGUMENT")
    return account.strip()


def _account_and_config(args: dict[str, Any], ctx: c.Ctx | None) -> tuple[str, dict[str, Any]]:
    if ctx is None:
        return _account(args), {}
    return c.account_of(PLUGIN, args, ctx)


def verify(account: str, config: dict[str, Any]) -> dict[str, Any]:
    result = _account_client().status(account)
    if result.get("status") != "connected":
        raise ValueError("番茄小说账号未登录或登录已失效，请先扫码登录")
    return {"ok": True, "account": account, "status": "connected"}


def account_profile(account: str, config: dict[str, Any]) -> dict[str, Any]:
    result = _account_client().status(account)
    if result.get("status") != "connected":
        raise ValueError("番茄小说账号未登录或登录已失效，请先扫码登录")
    title = config.get("title") if isinstance(config, dict) else ""
    name = title.strip() if isinstance(title, str) and title.strip() else account
    return c.account_profile("番茄小说", name)


def _bool_arg(value: Any) -> bool:
    return value is True or value == 1 or value == "1" or (isinstance(value, str) and value.lower() == "true")


def _directory(client: WebsiteClient, args: dict[str, Any]) -> dict[str, Any]:
    book_id = fanqie_id(args.get("book_id"), "book_id")
    simple = _bool_arg(args.get("simple"))
    paged = any(key in args for key in ("query", "chapter_number", "offset", "limit"))
    offset = integer_arg(args.get("offset"), 0, 0, 100000)
    limit = integer_arg(args.get("limit"), 50, 1, 200)
    data = client.directory(book_id, simple)
    if "chapter_number" in args:
        number = integer_arg(args.get("chapter_number"), 1, 1, 100000)
        if number > data["total"]:
            raise ApiError(400, "章号超过目录范围", "INVALID_ARGUMENT")
        return {**data, "chapters": data["chapters"][number - 1:number], "returned": 1,
                "has_more": False, "next_offset": None}
    if "query" in args:
        query = str(args.get("query") or "").strip()
        data["chapters"] = [chapter for chapter in data["chapters"] if query in str(chapter.get("title") or "")]
        data["total"] = len(data["chapters"])
    if not paged:
        return data
    chapters = data["chapters"][offset:offset + limit]
    has_more = offset + len(chapters) < data["total"]
    return {**data, "chapters": chapters, "offset": offset, "limit": limit, "returned": len(chapters),
            "has_more": has_more, "next_offset": offset + len(chapters) if has_more else None}


def _batch(client: WebsiteClient, args: dict[str, Any]) -> dict[str, Any]:
    book_id = fanqie_id(args.get("book_id"), "book_id")
    raw_ids = args.get("item_ids")
    if isinstance(raw_ids, str):
        ids = [part.strip() for part in raw_ids.split(",") if part.strip()]
    elif isinstance(raw_ids, list):
        ids = [str(part).strip() for part in raw_ids if str(part).strip()]
    else:
        ids = []
    if not ids or len(ids) > 20:
        raise ApiError(400, "每批需要1~20个章节ID", "INVALID_ARGUMENT")
    for item in ids:
        fanqie_id(item, "item_ids")
    chapters = []
    for item in ids:
        chapter = client.chapter(item)
        if chapter.get("book_id") != book_id:
            raise ApiError(400, "章节不属于指定书籍", "INVALID_ARGUMENT")
        chapters.append(chapter)
    return {"book_id": book_id, "chapters": chapters}


def _login_status(result: dict[str, Any]) -> dict[str, Any]:
    status = result.get("status")
    mapped = {
        "connected": "done", "done": "done",
        "waiting": "pending", "waiting_scan": "pending", "pending": "pending",
        "scanned": "scanned", "confirming": "scanned", "confirm": "scanned",
        "expired": "expired", "cancelled": "expired", "canceled": "expired",
    }.get(status, "pending")
    return {**result, "upstream_status": status, "status": mapped}


def execute(op: str, args: dict[str, Any], state: dict[str, Any], ctx: c.Ctx) -> Any:
    account, config = _account_and_config(args, ctx)
    if op == "search":
        client = _website_client()
        return client.search(
            args.get("key") if "key" in args else args.get("query"),
            integer_arg(args.get("tab_type"), 3, 0, 20),
            integer_arg(args.get("offset"), 0, 0, 10000),
            args.get("cursor"),
        )
    if op == "detail":
        return _website_client().detail(args.get("book_id"))
    if op == "directory":
        return _directory(_website_client(), args)
    if op == "chapter":
        return _website_client().chapter(args.get("item_id"), _bool_arg(args.get("raw")))
    if op == "batch":
        return _batch(_website_client(), args)
    if op == "comments":
        return _website_client().comments(
            args.get("book_id"),
            integer_arg(args.get("count"), 20, 1, 100),
            integer_arg(args.get("offset"), 0, 0, 100000),
            args.get("cursor"),
        )
    if op == "capabilities":
        return CAPABILITIES
    if op == "verify":
        return verify(account, config)
    if op == "login-start":
        result = _account_client().login_start(account)
        return _login_status(result)
    if op == "login-poll":
        key = args.get("key") or args.get("login_id")
        if not isinstance(key, str) or not key:
            raise ApiError(400, "key/login_id 必填", "INVALID_ARGUMENT")
        return _login_status(_account_client().login_poll(account, key))
    if op == "account-status":
        return _account_client().status(account)
    if op == "logout":
        return _account_client().logout(account)
    if op == "bookshelf":
        return _account_client().bookshelf(
            account,
            integer_arg(args.get("offset"), 0, 0, 100000),
            integer_arg(args.get("limit"), 20, 1, 100),
        )
    if op == "progress":
        return _account_client().progress(
            account,
            args.get("book_id") or None,
            integer_arg(args.get("offset"), 0, 0, 100000),
            integer_arg(args.get("limit"), 20, 1, 100),
        )
    if op == "highlight-books":
        return _account_client().highlight_books(
            account,
            integer_arg(args.get("offset"), 0, 0, 100000),
            integer_arg(args.get("limit"), 20, 1, 100),
        )
    if op == "highlights":
        return _account_client().highlights(
            account,
            args.get("book_id"),
            integer_arg(args.get("limit"), 20, 1, 100),
            args.get("cursor"),
        )
    if op == "export-highlights":
        return _account_client().export_highlights(
            args.get("book_id"),
            account,
            args.get("format") if isinstance(args.get("format"), str) else "markdown",
        )
    if op == "local-reading":
        action = args.get("action")
        if not isinstance(action, str) or not action:
            raise ApiError(400, "local-reading 需要 action", "INVALID_ARGUMENT")
        return reading_action(action, args, _reading_store(), _website_client())
    raise ValueError(f"unknown operation: {op}")


def listen(account: str, config: dict[str, Any]) -> None:
    """Fanqie is a read-only channel with no inbound message polling."""
    return


def send_job(account: str, config: dict[str, Any], job: dict[str, Any]) -> dict[str, Any]:
    return {"sent": False, "error": "番茄小说插件是只读渠道，不支持发送消息"}


def system(state: dict[str, Any], data: dict[str, Any], _ctx: c.Ctx) -> str:
    return SYSTEM_PROMPT


def run_agent_operation(op: str) -> int:
    return c.run_operation(PLUGIN, PDIR, SEED, op, execute)


def main() -> int:
    argv = sys.argv[1:]
    if argv[:1] == ["worker"]:
        try:
            return c.worker_entry(
                PLUGIN,
                PDIR,
                listen,
                send_job,
                receive_enabled=lambda config: False,
            )
        except Exception as exc:  # noqa: BLE001
            print(f"error: {exc}", file=sys.stderr)
            return 1
    if argv[:1] == ["_account"]:
        return c.run_account_hook(PLUGIN, PDIR, account_profile)
    if argv and argv[0] in ("--help", "-h", "help"):
        print(c.help_text(PLUGIN, OPS, extra=SYSTEM_PROMPT))
        return 0
    return c.run_domain(PLUGIN, PDIR, SEED, OPS, execute, system_fn=system)


if __name__ == "__main__":
    raise SystemExit(main())
