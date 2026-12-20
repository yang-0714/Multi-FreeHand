#!/usr/bin/env python3
"""Memory plugin: events, promises and world facts."""

from __future__ import annotations

import hashlib
import json
import math
import re
import sys
import unicodedata
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from _shared import common as c  # noqa: E402

PLUGIN = "memory"
PDIR = Path(__file__).resolve().parent
KINDS = ["event", "promise", "world_fact", "experience"]
EXPERIENCE_STATUSES = ["draft", "verified", "invalidated"]
SCOPES = ["line", "global", "all"]
SEED = {"version": 1, "memories": []}
OPS = {
    "add": "保存事件、承诺、世界事实或经验，支持当前 agent 或全局范围。",
    "find": "检索可见记忆；kind=experience,currentOnly=true 查当前有效经验；kind=promise,openOnly=true 查未结承诺。",
    "get": "按编号读取可见记忆；只取当前有依据的经验时指定 currentOnly=true。",
    "resolve": "完成或取消未结承诺；同结果重试返回原结案，冲突拒绝。",
    "review": "评审经验：promote 需要评审标准和证据，reject 需要拒绝原因。",
    "share_practice": "显式发布或撤回一条有当前全局来源的工作检查（不是人设试行）。",
    "forget": "删除一条可见记忆。",
}
HELP_EXTRA = """Operation details:
  所有操作参数为一个 JSON 对象（也可用 "-" 从 stdin 读取）；结果为 stdout JSON，出错时 stderr 输出 error 并以 1 退出。
  可见范围：当前 agent 的 line（由 MULTI_FREEHAND_AGENT 指定）和 global。
  plugins/internal/memory/state/config.json 支持 ttlDays（默认 7）和 promiseGraceDays（默认 3）；experience 不自动过期。

  add
    args:
      kind     必填: "event" | "promise" | "world_fact" | "experience"
      text     必填 string，记忆正文
      scope?   "line"（默认，仅当前 agent 可见）| "global"
      people?  string 数组；tags? string 数组；source? 来源或证据定位 string（最多 256 字符）
      dueAt?   promise 到期时间（Unix 毫秒）；dueDate? ISO 8601 字符串（仅 kind="promise" 可用）
      experience 专用: status? "draft"(默认)|"invalidated"；description? string；boundary? string；evidence? 待审数组。
      不可通过 add 直接设置 verified；用 review promote。
    returns: 新记录，含 memoryId、lineId（global 为 null）、kind、text、people、tags、learnedAt 等。
    example: multi-freehand plugin memory add '{"kind":"promise","text":"周五前回复","dueDate":"2026-12-18T09:00:00+08:00"}'

  find
    args: query? string（中英文关键词；省略则按时间倒序列出）；kind? "event"|"promise"|"world_fact"|"experience"；
      scope? "all"(默认)|"global"|"line"；limit? int（默认 20，最多 20）；offset? 非负 int（默认 0）
      currentOnly? boolean（默认 false）；true 仅与 kind="experience" 联用，须有当前有效评审与仍可查的来源。
      openOnly? boolean（默认 false）；true 仅与 kind="promise" 联用，排除已完成或取消的承诺。
      默认包括可见的历史；检索不写入状态。
    returns: 记录数组；带 query 时附相关度 score。

  get
    args: memoryId 必填 string；currentOnly? boolean（默认 false）。
    returns: 可见记录；不存在或不可见时报错。currentOnly=true 仅返回有当前评审与可查来源的经验。读取不写入状态。

  resolve
    args: memoryId 必填（必须为 promise）；outcome? "done"(默认)|"cancelled"
    首次结案记录 outcome、resolvedAt；相同结果重试返回原记录，不更新时间；不同结果不能覆盖原结案。

  review
    args: memoryId 必填（必须为 experience）；action 必填 "promote"|"reject"；
      promote 需要 promoteCriteria 非空 string 和 1–10 个未过期的 event/world_fact 的 memoryId。
      全局经验只引用全局证据；本线经验可引用本线或全局证据。reject 需要 rejectReason 非空 string。
    returns: 更新后的记录（status 为 verified/invalidated，含 reviewedAt）。

  share_practice
    args: memoryId 必填；发布需 action="publish", practice={when,action,check}；撤回用 action="withdraw"。
    本地编辑入口只发布有当期评审、全局范围来源及短适用条件的全局经验；一次最多展示一条。
    发布者应只填可跨渠道的检查抽象，不把具体人、对话或私有路径写入。
    仅分享这三个检查字段与完整的适用条件；不会将源记录、经验正文或私线内容注入对话。
    重新评审、撤回、删除或来源到期即停用，不自动回退到旧检查。

  forget
    args: memoryId 必填
    returns: {"forgotten": memoryId}

运行时内部操作（非 agent 命令）: facts（提供事实）、chat_turn_prefix（已发布工作检查）、system。"""

TOKEN_RE = re.compile(r"[a-z0-9]+|[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]+")
MAX_TEXT = 8000
MAX_ITEM = 256
MAX_LIST = 50
MAX_REVIEW_EVIDENCE = 10
FACTS_EXPERIENCE_BOUNDARY_LIMIT = 240
SHARED_PRACTICE_EDITOR = "chat-local-default"
REVIEW_EVIDENCE_KINDS = ("event", "world_fact")


def bounded_string(value: Any, label: str, *, limit: int = MAX_TEXT) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a non-empty string")
    value = value.strip()
    if len(value) > limit:
        raise ValueError(f"{label} exceeds {limit} characters")
    return value


def string_list(value: Any, label: str) -> list[str]:
    if not isinstance(value, list) or len(value) > MAX_LIST:
        raise ValueError(f"{label} must be a string array with at most {MAX_LIST} items")
    result = []
    for index, item in enumerate(value):
        result.append(bounded_string(item, f"{label}[{index}]", limit=MAX_ITEM))
    return result


def tokens(text: str) -> list[str]:
    result: list[str] = []
    for match in TOKEN_RE.finditer(str(text).lower()):
        part = match.group(0)
        if (part[0].isascii() and part[0].isalnum()) or len(part) == 1:
            result.append(part)
        else:
            result.extend(part[index] + part[index + 1] for index in range(len(part) - 1))
    return result


def rank(query: str, records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    terms = list(dict.fromkeys(tokens(query)))
    docs = [
        (
            record,
            tokens(
                " ".join(
                    [
                        str(record.get("text") or ""),
                        str(record.get("description") or ""),
                        str(record.get("boundary") or ""),
                        *[str(x) for x in record.get("people") or []],
                        *[str(x) for x in record.get("tags") or []],
                    ]
                )
            ),
        )
        for record in records
    ]
    average = sum(len(words) for _, words in docs) / (len(docs) or 1) or 1
    scored: list[tuple[float, dict[str, Any]]] = []
    for record, words in docs:
        score = 0.0
        for term in terms:
            frequency = words.count(term)
            if not frequency:
                continue
            count = sum(1 for _, other in docs if term in other)
            score += (
                math.log(1 + (len(docs) - count + 0.5) / (count + 0.5))
                * frequency
                * 2.2
                / (frequency + 1.2 * (0.25 + 0.75 * len(words) / average))
            )
        if score > 0:
            scored.append((score, {**record, "score": score}))
    scored.sort(key=lambda item: item[0], reverse=True)
    return [item[1] for item in scored]


def prune(state: dict[str, Any], config: dict[str, Any]) -> None:
    now = c.now_ms()
    ttl = float(config.get("ttlDays", 7)) * 86400000
    grace = float(config.get("promiseGraceDays", 3)) * 86400000
    kept = []
    for record in state.get("memories", []):
        if record.get("kind") == "experience":
            kept.append(record)
            continue
        plain = float(record.get("learnedAt", 0)) + ttl
        if record.get("kind") == "promise" and not record.get("resolvedAt"):
            deadline = max(plain, float(record.get("dueAt", record.get("learnedAt", 0))) + grace)
        else:
            deadline = plain
        if now <= deadline:
            kept.append(record)
    state["memories"] = kept


def visible(record: dict[str, Any], line_id: str) -> bool:
    return record.get("lineId") is None or record.get("lineId") == line_id


def is_open_promise(record: dict[str, Any]) -> bool:
    return record.get("kind") == "promise" and not record.get("resolvedAt")


def review_sources(records: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    # Callers prune the snapshot first. Derived experience cannot validate other experience.
    return {record["memoryId"]: record for record in records
            if isinstance(record, dict) and record.get("kind") in REVIEW_EVIDENCE_KINDS
            and isinstance(record.get("memoryId"), str) and "lineId" in record}


def current_only_arg(args: dict[str, Any]) -> bool:
    value = args.get("currentOnly", False)
    if not isinstance(value, bool):
        raise ValueError("currentOnly must be a boolean")
    return value


def checked_evidence(value: Any, lesson: dict[str, Any], sources: dict[str, dict[str, Any]]) -> list[str]:
    if not isinstance(value, list) or not 1 <= len(value) <= MAX_REVIEW_EVIDENCE:
        raise ValueError("Evidence must contain 1–10 memory IDs")
    ids = list(dict.fromkeys(bounded_string(item, "Evidence ID", limit=MAX_ITEM) for item in value))
    for item in ids:
        source = sources.get(item)
        if (source is None or item == lesson.get("memoryId") or "lineId" not in lesson
                or (source["lineId"] is not None and source["lineId"] != lesson["lineId"])):
            raise ValueError("Evidence must reference available events or world facts in scope")
    return ids


def has_current_review(lesson: dict[str, Any], sources: dict[str, dict[str, Any]]) -> bool:
    if lesson.get("status") != "verified" or type(lesson.get("reviewedAt")) is not int:
        return False
    try:
        bounded_string(lesson.get("promoteCriteria"), "promoteCriteria")
        checked_evidence(lesson.get("evidence"), lesson, sources)
    except ValueError:
        return False
    return True


def shared_text(value: Any, name: str, limit: int) -> str:
    # Short, whole fields, not arbitrary source excerpts or multiline prompt blocks.
    value = bounded_string(value, name, limit=limit)
    if any(unicodedata.category(ch) in {"Cc", "Cf", "Zl", "Zp"} for ch in value):
        raise ValueError(f"{name} must be a single line without control characters")
    return value


def checked_practice(value: Any) -> dict[str, str]:
    limits = {"when": 100, "action": 180, "check": 120}
    if not isinstance(value, dict) or value.keys() != limits.keys():
        raise ValueError("practice must contain exactly when, action and check")
    return {key: shared_text(value[key], f"practice.{key}", limit) for key, limit in limits.items()}


def checked_shared_lesson(lesson: dict[str, Any], sources: dict[str, dict[str, Any]]) -> str:
    if (lesson.get("kind") != "experience" or "lineId" not in lesson or lesson["lineId"] is not None
            or not has_current_review(lesson, sources)):
        raise ValueError("Shared practice requires a current global experience and global sources")
    return shared_text(lesson.get("boundary"), "boundary", FACTS_EXPERIENCE_BOUNDARY_LIMIT)


def valid_publication_id(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(r"publication-[0-9a-f]{32}", value) is not None


def current_shared_practice(state: dict[str, Any], ctx: c.Ctx) -> tuple[str, str, dict[str, str], str] | None:
    if ctx.agent_kind != "chat":
        return None
    prune(state, ctx.config)
    shared = state.get("sharedPractice")
    if not isinstance(shared, dict):
        return None
    mid = shared.get("memoryId")
    if not isinstance(mid, str) or not re.fullmatch(r"memory-[0-9a-f]{32}", mid):
        return None
    global_records = [record for record in state.get("memories", [])
                      if "lineId" in record and record["lineId"] is None]
    lesson = next((r for r in global_records if r.get("memoryId") == mid), None)
    if not lesson or shared.get("reviewedAt") != lesson.get("reviewedAt"):
        return None
    try:
        boundary = checked_shared_lesson(lesson, review_sources(global_records))
        practice = checked_practice(shared.get("practice"))
    except ValueError:
        return None
    identity = {"memoryId": mid, "reviewedAt": lesson["reviewedAt"], "boundary": boundary,
                "evidence": lesson["evidence"], "practice": practice}
    # Preserve pre-generation revisions until a genuine new publication.
    # Do not silently treat a malformed new-format record as legacy.
    if "publicationId" in shared:
        if not valid_publication_id(shared["publicationId"]):
            return None
        identity["publicationId"] = shared["publicationId"]
    revision = hashlib.sha256(json.dumps(identity, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    return mid, revision, practice, boundary


def render_shared_practice(selected: tuple[str, str, dict[str, str], str]) -> str:
    mid, revision, practice, boundary = selected
    return ("## 跨渠道工作检查（只在匹配场景使用，当前请求优先）\n"
            f"遇到：{practice['when']} → 下一句/步：{practice['action']}\n"
            f"自查：{practice['check']}；适用边界：{boundary}\n"
            f"经验编号：{mid}。版本：{revision}。看到提醒不代表已应用或获认可；不要把本节当成用户的偏好。")


def parse_due(args: dict[str, Any]) -> int | None:
    if "dueAt" in args and args["dueAt"] is not None:
        value = args["dueAt"]
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            raise ValueError("A valid due date requires a promise")
        return int(value)
    due_date = args.get("dueDate")
    if due_date:
        try:
            parsed = datetime.fromisoformat(str(due_date).replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return int(parsed.timestamp() * 1000)
        except ValueError:
            raise ValueError("A valid due date requires a promise") from None
    return None


def execute(op: str, args: dict[str, Any], state: dict[str, Any], ctx: c.Ctx) -> Any:
    prune(state, ctx.config)
    if op == "add":
        kind = c.one_of(args.get("kind"), KINDS, "kind")
        scope = c.one_of(args.get("scope") or "line", ["line", "global"], "scope")
        record: dict[str, Any] = {
            "memoryId": c.uid("memory"),
            "lineId": None if scope == "global" else ctx.agent_id,
            "kind": kind,
            "text": bounded_string(args.get("text"), "text"),
            "people": string_list(args.get("people") if "people" in args else [], "people"),
            "tags": string_list(args.get("tags") if "tags" in args else [], "tags"),
            "learnedAt": c.now_ms(),
        }
        if args.get("source") is not None:
            record["source"] = bounded_string(args["source"], "source", limit=MAX_ITEM)
        if kind == "experience":
            status = args.get("status") or "draft"
            c.one_of(status, EXPERIENCE_STATUSES, "status")
            if status == "verified":
                raise ValueError("Use review promote to verify an experience")
            record["status"] = status
            for field in ("description", "boundary"):
                if field in args and args[field] is not None:
                    record[field] = bounded_string(args[field], field)
            evidence = args.get("evidence")
            if evidence is not None:
                if not isinstance(evidence, list):
                    raise ValueError("evidence must be a list")
                record["evidence"] = evidence
        due = parse_due(args)
        if due is not None:
            if kind != "promise":
                raise ValueError("A valid due date requires a promise")
            record["dueAt"] = due
        state["memories"].append(record)
        return record
    records = [record for record in state.get("memories", []) if visible(record, ctx.agent_id)]
    if op == "find":
        scope = c.one_of(args.get("scope") or "all", SCOPES, "scope")
        kind = args.get("kind")
        if kind is not None:
            kind = c.one_of(kind, KINDS, "kind")
        current_only = current_only_arg(args)
        if current_only and kind != "experience":
            raise ValueError("currentOnly=true requires kind=experience")
        open_only = args.get("openOnly", False)
        if type(open_only) is not bool:
            raise ValueError("openOnly must be a boolean")
        if open_only and kind != "promise":
            raise ValueError("openOnly=true requires kind=promise")
        filtered = [
            record
            for record in records
            if (kind is None or record.get("kind") == kind)
            and (not open_only or is_open_promise(record))
            and (
                scope == "all"
                or (scope == "global" and record.get("lineId") is None)
                or (scope == "line" and record.get("lineId") == ctx.agent_id)
            )
        ]
        if current_only:
            sources = review_sources(records)  # Includes visible global sources for line experiences.
            filtered = [record for record in filtered if has_current_review(record, sources)]
        raw_limit = args.get("limit")
        if raw_limit is None:
            limit = 20
        else:
            parsed_limit = c.integer_arg(raw_limit, "limit")
            limit = 20 if parsed_limit == 0 else max(1, min(20, parsed_limit))
        offset = c.integer_arg(args.get("offset", 0), "offset")
        if offset < 0:
            raise ValueError("offset must not be negative")
        if args.get("query"):
            ranked = rank(str(args["query"]), filtered)
            return ranked[offset:offset + limit]
        ordered = sorted(filtered, key=lambda record: record.get("learnedAt", 0), reverse=True)
        return ordered[offset:offset + limit]
    record = next((item for item in records if item.get("memoryId") == args.get("memoryId")), None)
    if record is None:
        raise ValueError("Memory not found in this Line or global scope")
    if op == "get":
        if current_only_arg(args) and (record.get("kind") != "experience"
                                      or not has_current_review(record, review_sources(records))):
            raise ValueError("Memory is not a current experience with available evidence")
        return record
    def clear_shared() -> bool:
        current = state.get("sharedPractice")
        if isinstance(current, dict) and current.get("memoryId") == record["memoryId"]:
            state.pop("sharedPractice")
            return True
        return False

    if op == "share_practice":
        if ctx.agent_kind != "chat" or ctx.agent_id != SHARED_PRACTICE_EDITOR:
            raise ValueError("Only the local editor Chat can manage shared practice")
        action = c.one_of(args.get("action"), ["publish", "withdraw"], "action")
        if action == "withdraw":
            return {"memoryId": record["memoryId"], "withdrawn": clear_shared()}
        checked_shared_lesson(record, review_sources(records))
        practice = checked_practice(args.get("practice"))
        publication = {"memoryId": record["memoryId"], "reviewedAt": record["reviewedAt"],
                       "practice": practice}
        current = state.get("sharedPractice")
        if (isinstance(current, dict) and all(current.get(k) == v for k, v in publication.items())
                and ("publicationId" not in current or valid_publication_id(current["publicationId"]))):
            # An identical retry of the active publication does not break its watches.
            return current
        # Explicit withdrawal, re-review or replacement breaks continuity,
        # even if the editor subsequently publishes the same checked text.
        publication["publicationId"] = c.uid("publication")
        state["sharedPractice"] = publication
        return publication
    if op == "review":
        if record.get("kind") != "experience":
            raise ValueError("Only experiences can be reviewed")
        action = c.one_of(args.get("action"), ["promote", "reject"], "action")
        if action == "promote":
            criteria = bounded_string(args.get("promoteCriteria"), "promoteCriteria")
            evidence = checked_evidence(args.get("evidence"), record, review_sources(records))
            record["status"] = "verified"
            record["promoteCriteria"] = criteria
            record["evidence"] = evidence
            record.pop("rejectReason", None)
        else:
            record["status"] = "invalidated"
            record["rejectReason"] = c.need(args.get("rejectReason"), "rejectReason")
        record["reviewedAt"] = c.now_ms()
        clear_shared()
        return record
    if op == "resolve":
        if record.get("kind") != "promise":
            raise ValueError("Only promises can be resolved")
        outcome = c.one_of(args.get("outcome", "done"), ["done", "cancelled"], "outcome")
        if not is_open_promise(record):
            previous = record.get("outcome")
            if previous == outcome:
                return record
            if previous in ("done", "cancelled"):
                raise ValueError(f"Promise already resolved as {previous}; conflicting outcome rejected")
            raise ValueError("Promise already resolved; no recognized historical outcome to overwrite")
        record["outcome"] = outcome
        record["resolvedAt"] = c.now_ms()
        return record
    if op == "forget":
        clear_shared()
        state["memories"] = [item for item in state.get("memories", []) if item is not record]
        return {"forgotten": record["memoryId"]}
    raise ValueError(f"Unknown memory operation: {op}")


def promise_day_boundaries(ms: int) -> tuple[int, int, int]:
    day = datetime.fromtimestamp(ms / 1000).date()

    def midnight(days: int) -> int:
        # Use the host timezone for each date separately: a calendar day need
        # not be 24 hours, and its midnight can have a different UTC offset.
        local = datetime.combine(day + timedelta(days=days), time.min)
        return int(local.timestamp() * 1000)

    return midnight(0), midnight(1), midnight(4)


def summarize(text: Any, limit: int = 160) -> str:
    collapsed = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: limit - 1] + "…"


def facts_payload(state: dict[str, Any], ctx: c.Ctx) -> dict[str, Any] | None:
    prune(state, ctx.config)
    visible_records = [record for record in state.get("memories", [])
                       if isinstance(record, dict) and visible(record, ctx.agent_id)]
    sources = review_sources(visible_records)
    records = [record for record in visible_records
               if record.get("kind") != "experience" or has_current_review(record, sources)]
    if not records:
        return None
    now = c.now_ms()
    today, tomorrow, soon_end = promise_day_boundaries(now)
    ordered = sorted(
        records,
        key=lambda record: (record.get("learnedAt") or 0, str(record.get("memoryId"))),
        reverse=True,
    )
    unfinished = [record for record in records if is_open_promise(record)]
    due = sorted(
        [
            record
            for record in unfinished
            if isinstance(record.get("dueAt"), (int, float))
            and not isinstance(record.get("dueAt"), bool)
            and record["dueAt"] < tomorrow
        ],
        key=lambda record: (record.get("dueAt") or 0, str(record.get("memoryId"))),
    )
    soon = sorted(
        [
            record
            for record in unfinished
            if isinstance(record.get("dueAt"), (int, float))
            and not isinstance(record.get("dueAt"), bool)
            and tomorrow <= record["dueAt"] < soon_end
        ],
        key=lambda record: (record.get("dueAt") or 0, str(record.get("memoryId"))),
    )
    priority_ids = {record.get("memoryId") for record in [*due, *soon]}
    selected = [
        *due,
        *soon,
        *[record for record in ordered if record.get("memoryId") not in priority_ids],
    ][:2]

    def brief(record: dict[str, Any]) -> dict[str, Any]:
        item = {
            "memoryId": record.get("memoryId"),
            "kind": record.get("kind"),
            "scope": "global" if record.get("lineId") is None else "line",
            "text": summarize(record.get("text")),
            "learnedAt": record.get("learnedAt"),
        }
        if record.get("kind") == "experience" and isinstance(record.get("boundary"), str):
            boundary = re.sub(r"\s+", " ", record["boundary"]).strip()
            if len(boundary) > FACTS_EXPERIENCE_BOUNDARY_LIMIT:
                # Cutting a condition may remove a decisive exception. Do not show the claim on its own.
                item["text"] = "经验的适用条件较长；使用前先按 memoryId 查阅原文。"
                item["boundaryNeedsLookup"] = True
            elif boundary:
                item["boundary"] = boundary
        for field in ("dueAt", "resolvedAt", "outcome", "status"):
            if field in record:
                item[field] = record[field]
        return item

    return {
        "memories": [brief(record) for record in selected],
        "openPromises": len(unfinished),
        "duePromises": len(due),
        "overduePromises": len([record for record in due if (record.get("dueAt") or 0) < today]),
        "soonPromises": len(soon),
    }


def main(argv: list[str]) -> int:
    if argv in (["shared_current"], ["shared_current_proof"], ["chat_turn_prefix"]):
        ctx, _ = c.read_agent_input(c.Ctx(PLUGIN, PDIR))
        state = c.load_state(PDIR, SEED)
        selected = current_shared_practice(state, ctx) if isinstance(state, dict) else None
        if argv == ["chat_turn_prefix"]:
            if selected:
                print(render_shared_practice(selected))
        else:
            view = None
            if selected:
                view = {"memoryId": selected[0], "revision": selected[1]}
                if argv == ["shared_current_proof"]:
                    view["sectionSha256"] = hashlib.sha256(render_shared_practice(selected).encode("utf-8")).hexdigest()
            print(json.dumps(view))
        return 0
    if argv and argv[0] == "facts":
        ctx, _ = c.read_agent_input(c.Ctx(PLUGIN, PDIR))
        state = c.load_state(PDIR, SEED)
        if not isinstance(state, dict):
            state = json.loads(json.dumps(SEED))
        payload = facts_payload(state, ctx)
        if payload is not None:
            print(json.dumps(payload, ensure_ascii=False))
        return 0
    no_write = (lambda _state: None) if argv and argv[0] in ("get", "find") else None
    return c.run_domain(PLUGIN, PDIR, SEED, OPS, execute, system, extra_help=HELP_EXTRA, persist=no_write)


def system(_state: dict[str, Any], _data: dict[str, Any], _ctx: c.Ctx) -> str:
    return c.plugin_system(PLUGIN, PDIR, OPS)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
