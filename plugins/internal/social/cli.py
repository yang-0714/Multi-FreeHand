#!/usr/bin/env python3
"""Social plugin: people, identities, notes and open loops."""

from __future__ import annotations

import json
import copy
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from _shared import common as c  # noqa: E402
from _shared import events  # noqa: E402

PLUGIN = "social"
PDIR = Path(__file__).resolve().parent
SEED = {"version": 1, "people": {}}
OPS = {
    "upsert": "按渠道、账号和用户 ID 建立人物；相同显示名不会自动合并。",
    "record": "记录人物事实、偏好、事件、承诺以及待跟进事项。",
    "find": "按名字、别名、记录或渠道查找人物；可按笔记类型过滤并分页。",
    "profile": "读取完整人物档案。",
    "link": "显式关联同一个人的另一个渠道身份；可合并已有档案。",
}
MAX_TEXT = 4000
MAX_ITEM = 256
MAX_LIST = 50


def bounded_string(value: Any, label: str, *, limit: int = MAX_TEXT) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a non-empty string")
    value = value.strip()
    if len(value) > limit:
        raise ValueError(f"{label} exceeds {limit} characters")
    return value


def optional_string(value: Any, label: str, *, limit: int = MAX_TEXT) -> str | None:
    if value is None:
        return None
    return bounded_string(value, label, limit=limit)


def string_list(value: Any, label: str) -> list[str]:
    if not isinstance(value, list) or len(value) > MAX_LIST:
        raise ValueError(f"{label} must be a string array with at most {MAX_LIST} items")
    result = []
    for index, item in enumerate(value):
        result.append(bounded_string(item, f"{label}[{index}]", limit=MAX_ITEM))
    return result


HELP_EXTRA = """Shared Markdown（Chat 共享状态）:
  文件: <home>/shared/plugins/social/CHAT_PREFIX.md；<home> 由 --home / MULTI_FREEHAND_HOME 指定，默认 .multi-freehand。
  内容由 Agent 维护，可写需要跨会话保留的简短社交状态；同一实例的所有 Chat 共享，只放适合跨 Chat 共享的信息。
  插件启用时，Chat 每轮开始读取一次；修改在下一轮生效，进行中的 turn 保持原快照。Task 前缀不加载此文件。
  下列业务操作维护 JSON 人物档案；需要影响共享 Markdown 时，须显式编辑此文件。
  初始化仅为缺失文件复制模板；Social 初始模板为空，已有内容（含空文件）保留。
  请保持精炼；载入内容超过 2,048 字符时会收到整理提醒，正文仍完整载入。

  multi-freehand plugin social prefix-read chat
    返回 {"content":"当前完整内容","sha256":"当前版本"}；文件缺失时返回 {"content":"","sha256":null}。
  multi-freehand plugin social prefix-write chat < update.json
    update.json: {"expectedSha256":"刚读到的 sha256","content":"完整的新 Markdown"}
    仅在文件缺失时使用 expectedSha256: null；content: "" 清空文件，空文件仍有版本哈希。
    写入带版本校验并原子替换，返回新 content 和 sha256；版本冲突时重新读取、合并后重试。
  这两个命令由运行时统一提供，只支持 chat，通过 multi-freehand plugin 调用。
  也可直接编辑文件；直接编辑不参与版本校验。共享文件与插件目录里的初始模板分开，日常维护应修改共享文件。

Operation details:
  所有操作参数为一个 JSON 对象（也可用 "-" 从 stdin 读取）；结果为 stdout JSON，出错时 stderr 输出 error 并以 1 退出。
  身份默认值：channel/account 可从当前 Chat（MULTI_FREEHAND_AGENT 对应记录）继承；否则 channel 必填，account 默认 "default"。
  人物档案字段：personId、channel、account、externalUserId、identities、displayName?、relation?、aliases、notes、loops 等。

  upsert
    args: externalUserId 必填 string（渠道内用户 ID）；channel?、account?、displayName?、relation?、aliases?（string 数组）
    按 (channel, account, externalUserId) 精确匹配已有身份；未匹配则创建新人物。显示名相同不会自动合并。
    returns: 人物记录（含 personId、identities、aliases 等）。

  find
    args: query? string（对人物 JSON 做不区分大小写子串匹配，去除首尾空白）；
      kind? "fact"|"preference"|"event"|"commitment"（人物至少有一条该类笔记）；
      channel? string；account? string（需配合 channel）；
      limit? int（默认 20，最多 100）；offset? 非负 int（默认 0）
    returns: 匹配的人物数组（按 updatedAt 倒序，时间相同按 personId 倒序；无匹配返回 []）。

  profile
    args: personId 必填 string
    returns: 完整人物记录；不存在时报错 "Person not found"。

  record
    args: personId 必填 string；至少提供以下之一：
      note? object {"kind": "fact"|"preference"|"event"|"commitment" 必填, "text": string 必填}
      openLoop? string（新增待跟进事项，status="open"）；loopIdentity? {channel, account, externalUserId}
      loopRef? string（同一原始请求的定位符，最多 256 字，须与 openLoop 同传；不要存正文或凭据）。
      同身份同定位符重复登记，不重开已结案事项；同定位符改文字拒绝。不同定位符可开同文新事项。
      待办关联具体身份；有歧义时必须显式指定已有身份，不因 link 转移提醒渠道。
      更新事件只在匹配渠道与账号的 Chat 展示，正文通过 profile 显式查阅。
      closeLoopId? string（关闭已有待跟进事项）
    更新 lastInteractionAt 和 updatedAt；returns: 人物记录。

  link
    args: personId 必填 string；合并目标二选一：
      otherPersonId?: string（合并另一个已有人物）
      externalUserId? + channel? + account?（按渠道身份查找并合并；若该身份不存在则添加到 personId 下）
    合并会转移 identities、aliases（含对方 displayName）、notes、loops，并删除被合并人物。
    returns: 合并后的 personId 人物记录。

  事件查询: events（从 stdin 读取 {"agent": {...}}，返回可见事件元数据；不随 wake 自动投放）。
  运行时内部操作（非 agent 命令）: system。"""


def same(left: dict[str, Any], right: dict[str, Any]) -> bool:
    return all(left.get(key) == right.get(key) for key in ("channel", "account", "externalUserId"))


def find_identity(state: dict[str, Any], identity: dict[str, Any]) -> dict[str, Any] | None:
    for person in (state.get("people") or {}).values():
        if any(same(item, identity) for item in person_identities(person)):
            return person
    return None


def identity_args(args: dict[str, Any], ctx: c.Ctx) -> dict[str, Any]:
    agent = ctx.agent or {}
    channel = c.need(args.get("channel") or (agent.get("channel") if agent.get("kind") == "chat" else None), "channel")
    account = args.get("account") or (agent.get("account") if agent.get("kind") == "chat" else None) or "default"
    return {
        "channel": channel,
        "account": account,
        "externalUserId": c.need(args.get("externalUserId"), "externalUserId"),
    }


IDENTITY_FIELDS = ("channel", "account", "externalUserId")


def clean_identity(value: Any) -> dict[str, str] | None:
    if not isinstance(value, dict) or not all(isinstance(value.get(k), str) and value[k].strip()
                                              for k in IDENTITY_FIELDS):
        return None
    return {k: value[k] for k in IDENTITY_FIELDS}


def person_identities(person: dict[str, Any]) -> list[dict[str, str]]:
    candidates = person.get("identities") or []
    # Old records may contain only the primary identity.
    if not candidates:
        candidates = [person]
    result = []
    for value in candidates if isinstance(candidates, list) else []:
        identity = clean_identity(value)
        if identity and identity not in result:
            result.append(identity)
    return result


def loop_identity(loop: dict[str, Any], identities: list[dict[str, str]]) -> dict[str, str] | None:
    if "identity" in loop:
        identity = clean_identity(loop["identity"])
        return identity if identity in identities else None
    return identities[0] if len(identities) == 1 else None


def pin_old_loops(person: dict[str, Any]) -> None:
    # Preserve known legacy routes before identities change during a link.
    # Persist an unknown route as null rather than guess after a merge.
    identities = person_identities(person)
    for loop in person.get("loops") or []:
        if isinstance(loop, dict) and "identity" not in loop:
            loop["identity"] = loop_identity(loop, identities)


def new_loop_identity(person: dict[str, Any], args: dict[str, Any], ctx: c.Ctx) -> dict[str, str]:
    identities = person_identities(person)
    if "loopIdentity" in args:
        identity = clean_identity(args["loopIdentity"])
        if identity is None or identity not in identities:
            raise ValueError("loopIdentity must be a known identity of this person")
        return identity
    agent = ctx.agent or {}
    matching = [i for i in identities if i["channel"] == agent.get("channel") and i["account"] == agent.get("account")]
    if len(matching) == 1:
        return matching[0]
    if len(identities) == 1:
        return identities[0]
    raise ValueError("Ambiguous follow-up route; specify loopIdentity")


def _execute(op: str, args: dict[str, Any], state: dict[str, Any], ctx: c.Ctx) -> Any:
    people = state.setdefault("people", {})
    if op == "find":
        raw_query = args.get("query")
        if raw_query is not None and not isinstance(raw_query, str):
            raise ValueError("query must be a string")
        query = (raw_query or "").strip().lower()
        channel = optional_string(args.get("channel"), "channel", limit=MAX_ITEM)
        account = optional_string(args.get("account"), "account", limit=MAX_ITEM)
        if account is not None and channel is None:
            raise ValueError("channel is required when account is specified")
        kind = args.get("kind")
        if kind is not None:
            kind = c.one_of(kind, ["fact", "preference", "event", "commitment"], "kind")
        raw_limit = args.get("limit")
        if raw_limit is None:
            limit = 20
        else:
            parsed_limit = c.integer_arg(raw_limit, "limit")
            limit = 20 if parsed_limit == 0 else max(1, min(100, parsed_limit))
        offset = c.integer_arg(args.get("offset", 0), "offset")
        if offset < 0:
            raise ValueError("offset must not be negative")
        results = []
        for person in people.values():
            if query and query not in json.dumps(person, ensure_ascii=False).lower():
                continue
            if channel and not any(
                item.get("channel") == channel and (not account or item.get("account") == account)
                for item in person.get("identities") or []
            ):
                continue
            if kind and not any(item.get("kind") == kind for item in person.get("notes") or []):
                continue
            results.append(person)
        results.sort(
            key=lambda person: (person.get("updatedAt") or 0, str(person.get("personId") or "")),
            reverse=True,
        )
        return results[offset:offset + limit]
    if op == "upsert":
        identity = identity_args(args, ctx)
        person = find_identity(state, identity)
        if person is None:
            person = {
                "personId": c.uid("person"),
                **identity,
                "identities": [identity],
                "aliases": [],
                "notes": [],
                "loops": [],
                "createdAt": c.now_ms(),
            }
            people[person["personId"]] = person
        for field in ("displayName", "relation"):
            if field in args and args[field] is not None:
                person[field] = bounded_string(args[field], field, limit=MAX_ITEM)
        aliases = string_list(args["aliases"], "aliases") if "aliases" in args else []
        person["aliases"] = list(dict.fromkeys([*person.get("aliases", []), *aliases]))
        person["updatedAt"] = c.now_ms()
        return person
    person = people.get(args.get("personId"))
    if person is None:
        raise ValueError("Person not found")
    if op == "profile":
        return person
    if op == "record":
        note = args.get("note")
        if note is not None:
            if not isinstance(note, dict):
                raise ValueError("note must be an object")
            note_kind = c.one_of(note.get("kind"), ["fact", "preference", "event", "commitment"], "kind")
            note_text = bounded_string(note.get("text"), "note.text")
            source = optional_string(note.get("source"), "note.source", limit=MAX_ITEM)
            event_id = optional_string(note.get("eventId"), "note.eventId", limit=MAX_ITEM)
            duplicate = event_id and next((item for item in person.get("notes", []) if item.get("eventId") == event_id), None)
            if duplicate is None:
                item = {
                    "noteId": c.uid("note"),
                    "at": c.now_ms(),
                    "kind": note_kind,
                    "text": note_text,
                }
                if source is not None:
                    item["source"] = source
                if event_id is not None:
                    item["eventId"] = event_id
                person.setdefault("notes", []).append(item)
        for field in ("loopIdentity", "loopRef"):
            if field in args and not args.get("openLoop"):
                raise ValueError(f"{field} requires openLoop")
        if args.get("openLoop"):
            loop_text = c.need(args["openLoop"], "openLoop")
            ref = (bounded_string(args["loopRef"], "loopRef", limit=MAX_ITEM)
                   if "loopRef" in args else None)
            route = new_loop_identity(person, args, ctx)
            identities = person_identities(person)
            # A request ID survives closure. Without one, only the legacy
            # open-text deduplication is possible.
            duplicate = next((item for item in person.get("loops", [])
                              if loop_identity(item, identities) == route
                              and (item.get("loopRef") == ref if ref is not None else
                                   item.get("status") == "open" and item.get("text") == loop_text)), None)
            if duplicate is None:
                loop = {"loopId": c.uid("loop"), "text": loop_text, "status": "open",
                        "createdAt": c.now_ms(), "identity": route}
                if ref is not None:
                    loop["loopRef"] = ref
                person.setdefault("loops", []).append(loop)
            elif ref is not None:
                if duplicate.get("text") != loop_text:
                    raise ValueError("loopRef already belongs to a different openLoop")
                if note is None and not args.get("closeLoopId"):
                    return person  # a replay alone is not a new interaction
        if args.get("closeLoopId"):
            loop = next((item for item in person.get("loops", []) if item.get("loopId") == args["closeLoopId"]), None)
            if loop is None:
                raise ValueError("Follow-up loop not found")
            loop.update({"status": "closed", "closedAt": c.now_ms()})
        person["lastInteractionAt"] = c.now_ms()
    elif op == "link":
        if args.get("otherPersonId"):
            other = people.get(args["otherPersonId"])
            if other is None:
                raise ValueError("Other person not found")
            identity = None
        else:
            identity = identity_args(args, ctx)
            other = find_identity(state, identity)
        if other is not None and other is not person:
            pin_old_loops(person)
            pin_old_loops(other)
            identities = person_identities(person)
            person["identities"] = identities + [i for i in person_identities(other) if i not in identities]
            person["aliases"] = list(
                dict.fromkeys([*person.get("aliases", []), *other.get("aliases", []), *([other["displayName"]] if other.get("displayName") else [])])
            )
            person.setdefault("notes", []).extend(other.get("notes", []))
            person.setdefault("loops", []).extend(other.get("loops", []))
            person["lastInteractionAt"] = max(person.get("lastInteractionAt") or 0, other.get("lastInteractionAt") or 0)
            people.pop(other.get("personId"), None)
        elif identity is not None and not any(same(item, identity) for item in person.get("identities", [])):
            pin_old_loops(person)
            identities = person_identities(person)
            if identity not in identities:
                person["identities"] = [*identities, identity]
    else:
        raise ValueError(f"Unknown social operation: {op}")
    person["updatedAt"] = c.now_ms()
    return person


def execute(op: str, args: dict[str, Any], state: dict[str, Any], ctx: c.Ctx) -> Any:
    before = copy.deepcopy(state.get("people", {})) if op not in ("find", "profile") else None
    result = _execute(op, args, state, ctx)
    if before is None:
        return result
    person_id = result["personId"]
    previous = before.get(person_id, {})
    actor = f"agent:{ctx.agent_id}"
    def emit(kind, audience):
        events.append(state, actor=actor, kind=kind, resource=person_id, audience=audience)
    if op == "record":
        old_loops = {row["loopId"]: row for row in previous.get("loops", [])}
        for loop in result.get("loops", []):
            old = old_loops.get(loop["loopId"])
            if old is None or old.get("status") != loop.get("status"):
                route = loop_identity(loop, person_identities(result))
                emit("social.loop_opened" if loop.get("status") == "open" else "social.loop_closed",
                     {k: route[k] for k in ("channel", "account")} if route else {"lineId": ctx.agent_id})
        if previous.get("notes", []) != result.get("notes", []):
            agent = ctx.agent or {}
            emit("social.record", {"channel": agent["channel"], "account": agent["account"]}
                 if agent.get("kind") == "chat" and agent.get("channel") and agent.get("account")
                 else {"lineId": ctx.agent_id})
    else:
        # 时间戳变化不算业务更新；相同 upsert/link 重试不产生新事件。
        comparable = lambda row: {k: v for k, v in row.items() if k != "updatedAt"}
        if comparable(previous) != comparable(result):
            routes = {(i["channel"], i["account"]) for i in person_identities(result)}
            for channel, account in sorted(routes):
                emit(f"social.{op}", {"channel": channel, "account": account})
    return result


def main(argv: list[str]) -> int:
    if argv == ["events"]:
        return events.run(PLUGIN, PDIR, SEED)
    return c.run_domain(PLUGIN, PDIR, SEED, OPS, execute, system, extra_help=HELP_EXTRA)


def system(_state: dict[str, Any], _data: dict[str, Any], _ctx: c.Ctx) -> str:
    return c.plugin_system(PLUGIN, PDIR, OPS)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
