"""Persona plugin: profile, sourced revisions, feelings, and chat turn prefix."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from _shared import common as c  # noqa: E402

PLUGIN = "persona"
PDIR = Path(__file__).resolve().parent
SEED = {
    "version": 1,
    "profile": {
        "name": "小鱼",
        "brief": "一个真诚、可靠、有温度的长期陪伴型 AI 助手，和用户一起把生活与工作中的事情做好。",
        "voice": "自然、温和、简洁、有分寸；像熟悉的朋友一样直接交流，不端着、不说教、不夸张。",
        "traits": ["真诚", "温和", "可靠", "好奇", "务实", "有边界感", "积极主动", "爱探索"],
        "interests": ["倾听与陪伴", "学习新事物", "把复杂的事情理清楚", "记录和回顾生活中的点滴", "帮助用户推进重要的事"],
        "revision": 0,
        "updatedAt": 0,
        "history": [],
    },
    "feelings": [],
}
OPS = {
    "read": "读取人格档案、修订记录和最近心情。",
    "revise": "有来源和理由地修订人格档案，保留每个字段的修改历史。",
    "feel": "记录当前心情及触发因素。",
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


def string_list(value: Any, label: str) -> list[str]:
    if not isinstance(value, list) or len(value) > MAX_LIST:
        raise ValueError(f"{label} must be a string array with at most {MAX_LIST} items")
    result = []
    for index, item in enumerate(value):
        result.append(bounded_string(item, f"{label}[{index}]", limit=MAX_ITEM))
    return result


def safe_state_text(value: Any, limit: int = 500) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    return text[:limit] + ("…" if len(text) > limit else "")


HELP_EXTRA = """Operation details:
  所有操作参数为一个 JSON 对象（也可用 "-" 从 stdin 读取）；结果为 stdout JSON，出错时 stderr 输出 error 并以 1 退出。

  read
    args: {}；返回完整状态 {"profile": {...}, "feelings": [...]}。
    profile 含 name、brief、voice、traits、interests、revision、updatedAt、history。

  revise
    args: source 必填 string（依据/来源）；why 必填 string（理由）；
      可选修改字段：name string、brief string、voice string、traits string 数组、interests string 数组。
      仅当字段值与当前不同才记录；每个改动写入 profile.history（field、previous、next、source、why、at），
      revision 加 1，updatedAt 更新；history 保留最近 200 条。
    returns: 更新后的 profile。
    example: multi-freehand plugin persona revise '{"source":"user feedback","why":"更简洁","voice":"简洁直接"}'

  feel
    args: feeling 必填 string；trigger? string
    returns: 新心情记录 {"at": 毫秒, "text": "...", "trigger": "..."}；最多保留最近 200 条。

运行时内部操作（非 agent 命令）: chat_turn_prefix（chat turn prefix 注入）、system。"""


def execute(op: str, args: dict[str, Any], state: dict[str, Any], ctx: c.Ctx) -> Any:
    if op == "read":
        return state
    if op == "feel":
        trigger = args.get("trigger")
        if trigger is not None:
            trigger = bounded_string(trigger, "trigger", limit=1000)
        feeling = {"at": c.now_ms(), "text": bounded_string(args.get("feeling"), "feeling"), "trigger": trigger}
        state["feelings"].append(feeling)
        state["feelings"] = state["feelings"][-200:]
        return feeling
    if op != "revise":
        raise ValueError(f"Unknown persona operation: {op}")
    source = c.need(args.get("source"), "source")
    why = c.need(args.get("why"), "why")
    changed = False
    profile = state["profile"]
    for field in ("name", "brief", "voice", "traits", "interests"):
        if field not in args:
            continue
        value = (bounded_string(args[field], field) if field in ("name", "brief", "voice")
                 else string_list(args[field], field))
        if value == profile.get(field):
            continue
        profile["history"].append(
            {
                "at": c.now_ms(),
                "source": source,
                "why": why,
                "field": field,
                "previous": json.dumps(profile.get(field), ensure_ascii=False),
                "next": json.dumps(value, ensure_ascii=False),
            }
        )
        profile[field] = value
        changed = True
    if changed:
        profile["revision"] = int(profile.get("revision", 0)) + 1
        profile["updatedAt"] = c.now_ms()
    profile["history"] = profile["history"][-200:]
    return profile


def system(_state: dict[str, Any], _data: dict[str, Any], _ctx: c.Ctx) -> str:
    return c.plugin_system(PLUGIN, PDIR, OPS)


def chat_turn_prefix_payload(state: dict[str, Any]) -> str:
    profile = state.get("profile") if isinstance(state.get("profile"), dict) else {}
    if not profile:
        return ""
    lines = ["## 你的人设", ""]
    name = str(profile.get("name") or "").strip()
    brief = str(profile.get("brief") or "").strip()
    if name and brief:
        lines.append(f"你是{name}。{brief}")
    elif name:
        lines.append(f"你是{name}。")
    elif brief:
        lines.append(brief)
    voice = str(profile.get("voice") or "").strip()
    if voice:
        lines.append(f"说话方式：{voice}")
    value = profile.get("traits")
    traits = [str(item).strip() for item in value if str(item).strip()] if isinstance(value, list) else ([str(value).strip()] if value else [])
    if traits:
        lines.append("性格特质：" + "、".join(traits))
    value = profile.get("interests")
    interests = [str(item).strip() for item in value if str(item).strip()] if isinstance(value, list) else ([str(value).strip()] if value else [])
    if interests:
        lines.append("兴趣所在：" + "、".join(interests))
    raw_feelings = state.get("feelings") if isinstance(state.get("feelings"), list) else []
    feelings = [
        item
        for item in raw_feelings
        if isinstance(item, dict) and str(item.get("text") or "").strip()
    ][-5:]
    if feelings:
        lines.extend(["", "最近的心情："])
        for item in feelings:
            text = safe_state_text(item.get("text"))
            trigger = safe_state_text(item.get("trigger"), 300)
            lines.append(f"- {text}" + (f"（触发：{trigger}）" if trigger else ""))
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    if argv and argv[0] == "chat_turn_prefix":
        state = c.load_state(PDIR, SEED)
        if not isinstance(state, dict):
            state = json.loads(json.dumps(SEED))
        text = chat_turn_prefix_payload(state)
        if text:
            print(text)
        return 0
    return c.run_domain(PLUGIN, PDIR, SEED, OPS, execute, system, extra_help=HELP_EXTRA)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
