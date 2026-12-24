"""Local reading data for the Fanqie plugin: bookshelf, notes, activity stats, backups, updates and discovery.

Ported from the MIT-licensed fysh1010/mcp-server-fanqie reading.mjs/reading-data.mjs/reading-discovery.mjs.
Local records are kept separate from official Fanqie account data.
"""
from __future__ import annotations

import json
import re
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fanqie_client import ApiError, WebsiteClient, fanqie_id, integer_arg

SHANGHAI = timezone(timedelta(hours=8))
PROFILE_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,23}$")
EVENT_RE = re.compile(r"^[a-zA-Z0-9_-]{1,80}$")
ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T")


def now_iso() -> str:
    now = datetime.now(timezone.utc)
    return now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"


def day_of(value: str) -> str:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ApiError(400, "时间格式无效", "INVALID_ARGUMENT") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(SHANGHAI).strftime("%Y-%m-%d")


def _valid_timestamp(value: Any) -> bool:
    if not isinstance(value, str) or not ISO_RE.match(value):
        return False
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
        return True
    except ValueError:
        return False


class ReadingStore:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def path(self, profile: str) -> Path:
        if not isinstance(profile, str) or not PROFILE_RE.fullmatch(profile):
            raise ApiError(400, "阅读配置名无效", "INVALID_ARGUMENT")
        return self.root / f"{profile}.json"

    def read(self, profile: str) -> dict[str, Any]:
        path = self.path(profile)
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            value = {}
        except (OSError, ValueError) as exc:
            raise ApiError(500, f"无法读取本地阅读数据: {exc}", "LOCAL_STORAGE_ERROR") from None
        if not isinstance(value, dict):
            value = {}
        value["version"] = 1
        for section in ("books", "notes", "activity"):
            if not isinstance(value.get(section), dict):
                value[section] = {}
        return value

    def write(self, profile: str, data: dict[str, Any]) -> None:
        import os
        path = self.path(profile)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)


def _backup_fail() -> None:
    raise ApiError(400, "备份格式或记录字段无效", "INVALID_ARGUMENT")


def _text(value: Any, maximum: int = 1000) -> bool:
    return isinstance(value, str) and len(value) <= maximum


def validate_backup(raw: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(raw, str) or len(raw.encode("utf-8")) > 5 * 1024 * 1024:
        _backup_fail()
    try:
        backup = json.loads(raw)
    except ValueError:
        _backup_fail()
    if (not isinstance(backup, dict) or backup.get("format") != "fanqie-reading"
            or backup.get("version") != 1 or not isinstance(backup.get("data"), dict)):
        _backup_fail()
    result: dict[str, dict[str, Any]] = {"books": {}, "notes": {}, "activity": {}}
    for section in result:
        rows = backup["data"].get(section, {})
        if not isinstance(rows, dict) or len(rows) > 20000:
            _backup_fail()
        for key, row in rows.items():
            if key in ("__proto__", "constructor", "prototype") or not isinstance(row, dict) \
                    or not _valid_timestamp(row.get("updated_at")):
                _backup_fail()
            clean: dict[str, Any] = {"updated_at": row["updated_at"]}
            try:
                clean["book_id"] = fanqie_id(row.get("book_id"), "book_id")
            except ApiError:
                _backup_fail()
            if section == "books":
                if key != clean["book_id"]:
                    _backup_fail()
                for field in ("book_name", "tags"):
                    if field in row:
                        if not _text(row[field]):
                            _backup_fail()
                        clean[field] = row[field]
                if "status" in row:
                    if row["status"] not in ("want", "reading", "finished"):
                        _backup_fail()
                    clean["status"] = row["status"]
                if "item_id" in row:
                    try:
                        clean["item_id"] = fanqie_id(row["item_id"], "item_id")
                    except ApiError:
                        _backup_fail()
                for field, upper in (("scroll_top", 10_000_000), ("paragraph_index", 1_000_000),
                                     ("paragraph_offset", 1_000_000)):
                    if field in row:
                        value = row[field]
                        if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= upper:
                            _backup_fail()
                        clean[field] = value
                if "watch" in row:
                    watch = row["watch"]
                    if (not isinstance(watch, dict) or not _valid_timestamp(watch.get("checked_at"))
                            or isinstance(watch.get("total"), bool) or not isinstance(watch.get("total"), int)
                            or watch["total"] < 0 or not _text(watch.get("latest_title"))):
                        _backup_fail()
                    latest_id = watch.get("latest_item_id")
                    if latest_id is not None:
                        try:
                            latest_id = fanqie_id(latest_id, "latest_item_id")
                        except ApiError:
                            _backup_fail()
                    clean["watch"] = {
                        "checked_at": watch["checked_at"], "total": watch["total"],
                        "latest_title": watch["latest_title"], "latest_item_id": latest_id,
                    }
            else:
                identity = "note_id" if section == "notes" else "event_id"
                if key != row.get(identity) or not EVENT_RE.fullmatch(key):
                    _backup_fail()
                clean[identity] = key
                try:
                    clean["item_id"] = fanqie_id(row.get("item_id"), "item_id")
                except ApiError:
                    _backup_fail()
                if section == "notes":
                    if row.get("kind") not in ("bookmark", "highlight", "note") \
                            or not _valid_timestamp(row.get("created_at")):
                        _backup_fail()
                    clean["kind"] = row["kind"]
                    clean["created_at"] = row["created_at"]
                    for field, maximum in (("text", 20000), ("thought", 20000), ("tags", 1000),
                                           ("book_name", 1000), ("chapter_title", 1000)):
                        if field in row:
                            if not _text(row[field], maximum):
                                _backup_fail()
                            clean[field] = row[field]
                    clean.setdefault("text", "")
                    clean.setdefault("thought", "")
                    if (clean["kind"] == "highlight" and not clean["text"].strip()) or (
                        clean["kind"] == "note" and not clean["thought"].strip()
                    ):
                        _backup_fail()
                    if "paragraph_index" in row:
                        value = row["paragraph_index"]
                        if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 1_000_000:
                            _backup_fail()
                        clean["paragraph_index"] = value
                else:
                    seconds = row.get("seconds")
                    if isinstance(seconds, bool) or not isinstance(seconds, int) or not 1 <= seconds <= 60 \
                            or row.get("day") != day_of(row["updated_at"]):
                        _backup_fail()
                    clean["seconds"] = seconds
                    clean["day"] = row["day"]
            result[section][key] = clean
    return result


def statistics(data: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
    start = str(args.get("start_date") or "0001-01-01")
    end = str(args.get("end_date") or "9999-12-31")

    def valid_date(text: str) -> bool:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
            return False
        try:
            date.fromisoformat(text)
            return True
        except ValueError:
            return False

    if not valid_date(start) or not valid_date(end):
        raise ApiError(400, "日期必须是有效 YYYY-MM-DD", "INVALID_ARGUMENT")
    if start > end:
        raise ApiError(400, "开始日期不能晚于结束日期", "INVALID_ARGUMENT")
    wanted_book = fanqie_id(args.get("book_id"), "book_id") if args.get("book_id") else None
    days: dict[str, int] = {}
    books: dict[str, int] = {}
    chapters: set[str] = set()
    for row in (data.get("activity") or {}).values():
        if not isinstance(row, dict):
            continue
        day = row.get("day")
        if not isinstance(day, str) or day < start or day > end:
            continue
        if wanted_book and row.get("book_id") != wanted_book:
            continue
        seconds = row.get("seconds") if isinstance(row.get("seconds"), int) else 0
        days[day] = days.get(day, 0) + seconds
        book_id = str(row.get("book_id"))
        books[book_id] = books.get(book_id, 0) + seconds
        chapters.add(f"{book_id}:{row.get('item_id')}")
    return {
        "source": "local_activity", "timezone": "Asia/Shanghai", "start_date": start, "end_date": end,
        "seconds": sum(days.values()), "reading_days": len(days), "books_read": len(books),
        "chapters_visited": len(chapters),
        "daily": [{"date": key, "seconds": days[key]} for key in sorted(days)],
        "books": [
            {"book_id": key, "book_name": (data.get("books", {}).get(key) or {}).get("book_name") or key,
             "seconds": seconds}
            for key, seconds in sorted(books.items(), key=lambda item: -item[1])
        ],
        "notice": "仅统计本地上报的活跃阅读时间；访问章节不代表读完，不包含官方 App 历史。",
    }


def discover_books(books: list[dict[str, Any]], args: dict[str, Any], client: WebsiteClient) -> dict[str, Any]:
    limit = integer_arg(args.get("limit"), 10, 1, 20)
    seed = next((book for book in books if book.get("book_id") == str(args.get("book_id"))), None) \
        if args.get("book_id") else None
    if args.get("book_id") and seed is None:
        raise ApiError(404, "相似推荐的书籍不在本地书架", "NOT_FOUND")
    explicit = str(args.get("query") or "").strip()
    if len(explicit) > 100:
        raise ApiError(400, "推荐关键词最多100字", "INVALID_ARGUMENT")
    terms: dict[str, int] = {}
    if explicit:
        terms[explicit] = 1
    else:
        for book in ([seed] if seed else books):
            for tag in re.split(r"[,，、;；\n]", str(book.get("tags") or "")):
                tag = tag.strip()
                if tag and len(tag) <= 100:
                    terms[tag] = terms.get(tag, 0) + 1
    author: str | None = None
    if not terms and seed:
        detail = client.detail(seed["book_id"])
        author_value = detail.get("author")
        if isinstance(author_value, str) and author_value.strip() and len(author_value) <= 100:
            author = author_value.strip()
            terms[author] = 1
    queries = [term for term, _ in sorted(terms.items(), key=lambda item: -item[1])[:3]]
    if not queries:
        raise ApiError(400, "请提供推荐关键词，或先给书架里的书添加题材标签", "INVALID_ARGUMENT")
    known = {str(book.get("book_id")) for book in books}
    candidates: dict[str, dict[str, Any]] = {}
    sources: set[str] = set()
    warnings: list[dict[str, str]] = []
    for query in queries:
        try:
            result = client.search(query, 3, 0)
        except ApiError as exc:
            warnings.append({"query": query, "message": exc.message})
            continue
        sources.add(str(result.get("source") or "unknown"))
        if result.get("warning"):
            warnings.append({"query": query, "message": str(result["warning"])})
        low = query.lower()
        for book in result.get("results") or []:
            book_id = book.get("book_id")
            if not isinstance(book_id, str) or not re.fullmatch(r"\d{1,24}", book_id) or book_id in known:
                continue
            metadata = " ".join(str(book.get(field) or "") for field in ("book_name", "author", "abstract")).lower()
            if (book.get("author") != author) if author else (low not in metadata):
                continue
            candidate = candidates.setdefault(book_id, {**book, "reasons": []})
            reason = f"同作者：{author}" if author else f"公开元数据匹配：{query}"
            if reason not in candidate["reasons"]:
                candidate["reasons"].append(reason)
    ordered = sorted(candidates.values(), key=lambda book: (-len(book["reasons"]), book["book_id"]))[:limit]
    return {
        "source": "metadata_discovery", "upstream_sources": sorted(sources), "queries": queries,
        "warnings": warnings, "results": ordered,
        "notice": "基于标签、关键词或同作者的候选书单；排除本地书架已有书，仅检查每个关键词首屏，不代表官方个性化推荐或全站排序。",
    }


def reading_action(
    action: str,
    args: dict[str, Any],
    store: ReadingStore,
    client: WebsiteClient | None = None,
) -> dict[str, Any]:
    profile = str(args.get("profile") or "default")
    store.path(profile)
    if action == "recommend":
        if args.get("book_id"):
            fanqie_id(args.get("book_id"), "book_id")
        snapshot = store.read(profile)
        books = list(snapshot["books"].values())
        return discover_books(books, args, client or WebsiteClient())
    directory = None
    if action == "updates-check":
        book_id = fanqie_id(args.get("book_id"), "book_id")
        directory = (client or WebsiteClient()).directory(book_id)
    data = store.read(profile)
    if action == "stats":
        if args.get("book_id"):
            fanqie_id(args.get("book_id"), "book_id")
        return statistics(data, args)
    if action == "activity":
        event_id = args.get("event_id")
        if not isinstance(event_id, str) or not EVENT_RE.fullmatch(event_id):
            raise ApiError(400, "event_id 必须是稳定的唯一标识", "INVALID_ARGUMENT")
        book_id = fanqie_id(args.get("book_id"), "book_id")
        item_id = fanqie_id(args.get("item_id"), "item_id")
        seconds = integer_arg(args.get("seconds"), 0, 1, 60)
        if seconds is None or seconds < 1:
            raise ApiError(400, "seconds 必须为1-60秒", "INVALID_ARGUMENT")
        old = data["activity"].get(event_id)
        if old is not None:
            if old.get("book_id") != book_id or old.get("item_id") != item_id or old.get("seconds") != seconds:
                raise ApiError(409, "event_id 已用于另一条记录", "CONFLICT")
            return {"source": "local_activity", "recorded": False}
        updated_at = now_iso()
        data["activity"][event_id] = {
            "event_id": event_id, "book_id": book_id, "item_id": item_id,
            "seconds": seconds, "updated_at": updated_at, "day": day_of(updated_at),
        }
        store.write(profile, data)
        return {"source": "local_activity", "recorded": True}
    if action == "backup-export":
        content = json.dumps({
            "format": "fanqie-reading", "version": 1, "exported_at": now_iso(),
            "data": {"books": data["books"], "notes": data["notes"], "activity": data["activity"]},
        }, ensure_ascii=False, indent=2)
        validate_backup(content)
        return {"source": "local_reading", "content": content, "bytes": len(content.encode("utf-8"))}
    if action in ("backup-preview", "backup-restore"):
        incoming = validate_backup(args.get("content"))
        counts: dict[str, dict[str, int]] = {}
        for section in ("books", "notes", "activity"):
            target = data.setdefault(section, {})
            counts[section] = {"added": 0, "updated": 0, "kept": 0}
            for key, row in incoming[section].items():
                old = target.get(key)
                if old is not None and (section == "activity" or str(old.get("updated_at")) >= str(row.get("updated_at"))):
                    counts[section]["kept"] += 1
                    continue
                counts[section]["updated" if old is not None else "added"] += 1
                target[key] = row
        if action == "backup-restore":
            store.write(profile, data)
        return {
            "source": "local_reading", "restored": action == "backup-restore", "counts": counts,
            "policy": "合并记录，保留较新版本；不删除现有资料，不导入账号凭据。",
        }
    if action == "list":
        query = str(args.get("query") or "").lower()
        status = args.get("status")
        books = [
            book for book in data["books"].values()
            if query in " ".join(str(book.get(field) or "") for field in ("book_name", "tags")).lower()
            and (not status or book.get("status") == status)
        ]
        books.sort(key=lambda book: str(book.get("updated_at") or ""), reverse=True)
        return {"source": "local_reading", "books": books, "total": len(books)}
    if action in ("notes-list", "notes-add", "notes-update", "notes-delete", "notes-export"):
        notes = data["notes"]
        if action in ("notes-list", "notes-export"):
            book_filter = fanqie_id(args.get("book_id"), "book_id") if args.get("book_id") else None
            kind = args.get("kind")
            if kind and kind not in ("bookmark", "highlight", "note"):
                raise ApiError(400, "笔记类型无效", "INVALID_ARGUMENT")
            query = str(args.get("query") or "").strip().lower()
            matched = [
                note for note in notes.values()
                if (not book_filter or note.get("book_id") == book_filter)
                and (not kind or note.get("kind") == kind)
                and (not query or query in " ".join(str(note.get(field) or "") for field in (
                    "book_name", "chapter_title", "text", "thought", "tags")).lower())
            ]
            matched.sort(key=lambda note: str(note.get("updated_at") or ""), reverse=True)
            if action == "notes-export":
                content = "# 本地阅读笔记\n\n" + "\n\n".join(
                    f"## {note.get('book_name') or note.get('book_id')} · {note.get('chapter_title') or note.get('item_id')}\n\n"
                    f"{note.get('text') or ''}"
                    + (f"\n\n想法：{note.get('thought')}" if note.get("thought") else "")
                    + f"\n\n来源：https://fanqienovel.com/reader/{note.get('item_id')}"
                    for note in matched
                )
                return {"source": "local_notes", "total": len(matched), "content": content}
            offset = integer_arg(args.get("offset"), 0, 0, 1_000_000)
            limit = integer_arg(args.get("limit"), 50, 1, 200)
            page = matched[offset:offset + limit]
            has_more = offset + limit < len(matched)
            return {"source": "local_notes", "notes": page, "total": len(matched), "has_more": has_more,
                    "next_offset": offset + limit if has_more else None}
        if action == "notes-delete":
            note_id = args.get("note_id")
            if not isinstance(note_id, str) or not note_id or len(note_id) > 128:
                raise ApiError(400, "note_id 无效", "INVALID_ARGUMENT")
            if note_id not in notes:
                raise ApiError(404, "本地笔记不存在", "NOT_FOUND")
            del notes[note_id]
            store.write(profile, data)
            return {"source": "local_notes", "deleted": True, "note_id": note_id}
        old = notes.get(args.get("note_id")) if action == "notes-update" else None
        if action == "notes-update" and old is None:
            raise ApiError(404, "本地笔记不存在", "NOT_FOUND")
        if old is not None:
            note = dict(old)
        else:
            note = {"note_id": str(uuid.uuid4()), "book_id": fanqie_id(args.get("book_id"), "book_id"),
                    "item_id": fanqie_id(args.get("item_id"), "item_id"), "kind": args.get("kind") or "note",
                    "created_at": now_iso(), "text": "", "thought": ""}
        for key in ("text", "thought", "tags", "book_name", "chapter_title"):
            if key in args:
                value = args[key]
                maximum = 20000 if key in ("text", "thought") else 1000
                if not isinstance(value, str) or len(value) > maximum:
                    raise ApiError(400, "笔记字段过长或格式错误", "INVALID_ARGUMENT")
                note[key] = value
        if note.get("kind") not in ("bookmark", "highlight", "note"):
            raise ApiError(400, "笔记类型必须是 bookmark/highlight/note", "INVALID_ARGUMENT")
        if (note["kind"] == "highlight" and not str(note.get("text") or "").strip()) or (
            note["kind"] == "note" and not str(note.get("thought") or "").strip()
        ):
            raise ApiError(400, "划线原文或想法不能为空", "INVALID_ARGUMENT")
        if "paragraph_index" in args:
            note["paragraph_index"] = integer_arg(args.get("paragraph_index"), 0, 0, 1_000_000)
        note["updated_at"] = now_iso()
        notes[note["note_id"]] = note
        store.write(profile, data)
        return {"source": "local_notes", "note": note}
    book_id = fanqie_id(args.get("book_id"), "book_id")
    if action == "updates-check":
        book = data["books"].get(book_id)
        if book is None:
            raise ApiError(404, "请先将书加入本地书架", "NOT_FOUND")
        chapters = directory.get("chapters") if isinstance(directory, dict) else None
        if not isinstance(chapters, list) or directory.get("total") != len(chapters):
            raise ApiError(502, "目录不完整，未更新追更记录", "UPSTREAM_FORMAT")
        previous = book.get("watch") if isinstance(book.get("watch"), dict) else None
        previous_index = next((i for i, ch in enumerate(chapters)
                               if previous and ch.get("item_id") == previous.get("latest_item_id")), -1)
        read_index = next((i for i, ch in enumerate(chapters) if ch.get("item_id") == book.get("item_id")), -1)
        watch = {
            "checked_at": now_iso(), "total": len(chapters),
            "latest_item_id": chapters[-1].get("item_id") if chapters else None,
            "latest_title": chapters[-1].get("title") if chapters else "",
        }
        book["watch"] = watch
        book["updated_at"] = watch["checked_at"]
        store.write(profile, data)
        return {
            "source": "website_directory", "book_id": book_id, **watch,
            "first_check": previous is None,
            "new_chapters": None if previous is None else (
                len(chapters) if previous.get("total") == 0 else
                len(chapters) - previous_index - 1 if previous_index >= 0 else None
            ),
            "unread_after_position": len(chapters) - read_index - 1 if read_index >= 0 else None,
            "next_item_id": chapters[read_index + 1].get("item_id") if read_index >= 0 and read_index + 1 < len(chapters) else None,
            "notice": "首次检查建立基线；目录中找不到旧位置时返回未知。未读数不含当前章节，未判断是否已读完。",
        }
    if action == "get":
        return {"source": "local_reading", "book": data["books"].get(book_id)}
    if action != "save":
        raise ApiError(404, "阅读操作不存在", "NOT_FOUND")
    book = {**(data["books"].get(book_id) or {}), "book_id": book_id}
    for key in ("book_name", "tags", "status"):
        if key in args:
            value = args[key]
            if not isinstance(value, str) or len(value) > 1000 or (
                key == "status" and value not in ("want", "reading", "finished")
            ):
                raise ApiError(400, "阅读字段无效", "INVALID_ARGUMENT")
            book[key] = value
    if "item_id" in args:
        item = fanqie_id(args.get("item_id"), "item_id")
        if book.get("item_id") != item:
            book["scroll_top"] = 0
            book["paragraph_index"] = 0
            book["paragraph_offset"] = 0
        book["item_id"] = item
    for field, upper in (("paragraph_index", 1_000_000), ("paragraph_offset", 1_000_000), ("scroll_top", 10_000_000)):
        if field in args:
            book[field] = integer_arg(args.get(field), 0, 0, upper)
    book["updated_at"] = now_iso()
    data["books"][book_id] = book
    store.write(profile, data)
    return {"source": "local_reading", "book": book}
