"""Persona records and explicit legacy context preview; shared context lives in Markdown."""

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
        "brief": "",
        "voice": "自然、温和、简洁、有分寸；像熟悉的朋友一样直接交流，不端着、不说教、不夸张。",
        "traits": ["真诚", "温和", "可靠", "好奇", "务实", "有边界感", "积极主动", "爱探索"],
        "interests": ["倾听与陪伴", "学习新事物", "把复杂的事情理清楚", "记录和回顾生活中的点滴", "帮助用户推进重要的事"],
        "revision": 0,
        "updatedAt": 0,
        "history": [],
    },
    "feelings": [],
    "learning": [],
}
OPS = {
    "read": "读取人格档案、修订记录和最近心情。",
    "revise": "有来源和理由地修订人格档案，保留每个字段的修改历史。",
    "feel": "记录当前心情及触发因素。",
    "observe": "记录一条待验证的人设/表达习惯候选；不会自动注入对话。",
    "promote": "在明确确认后，将有证据、当前试行有明确正面且无明确负面应用反馈的习惯提升为 active。",
    "attach_evidence": "为候选关联可读的脱敏证据，并可定义遇到什么、下一步做什么、如何自查。",
    "start_trial": "明确确认后，仅在当前 Chat 短期试行有证据的候选。",
    "select": "按显式场景只读查当前 Chat 最多一条可用的结构化规则，不记为应用。",
    "trial_report": "只读查看当前 Chat 指定规则最近一轮的实际变化登记和反馈证据。",
    "applied": "在实际回复或行动后记录一次应用；未收到反馈时默认为未知。",
    "feedback": "记录习惯实际应用后的正面、负面或未知反馈。",
    "retire": "撤回一条已试行或已启用的习惯。",
}
MAX_TEXT = 4000
MAX_ITEM = 256
MAX_LIST = 50
MAX_EXPLICIT_FEEDBACK = 50
MAX_UNKNOWN_FEEDBACK = 20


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


HELP_EXTRA = """Shared Markdown（Chat 共享状态）:
  文件: <home>/shared/plugins/persona/CHAT_PREFIX.md；<home> 由 --home / MULTI_FREEHAND_HOME 指定，默认 .multi-freehand。
  内容由 Agent 维护，可写当前人设和表达偏好；同一实例的所有 Chat 共享，只放适合跨 Chat 共享的信息。
  插件启用时，Chat 每轮开始读取一次；修改在下一轮生效，进行中的 turn 保持原快照。Task 前缀不加载此文件。
  下列业务操作维护 JSON 记录；revise、feel、promote 等操作之后，需要影响 Chat 人设时须显式编辑此文件。
  初始化仅为缺失文件复制“小鱼”的初始人设模板；已有内容（含空文件）保留。
  请保持精炼；载入内容超过 2,048 字符时会收到整理提醒，正文仍完整载入。

  multi-freehand plugin persona prefix-read chat
    返回 {"content":"当前完整内容","sha256":"当前版本"}；文件缺失时返回 {"content":"","sha256":null}。
  multi-freehand plugin persona prefix-write chat < update.json
    update.json: {"expectedSha256":"刚读到的 sha256","content":"完整的新 Markdown"}
    仅在文件缺失时使用 expectedSha256: null；content: "" 清空文件，空文件仍有版本哈希。
    写入带版本校验并原子替换，返回新 content 和 sha256；版本冲突时重新读取、合并后重试。
  这两个命令由运行时统一提供，只支持 chat，通过 multi-freehand plugin 调用。
  也可直接编辑文件；直接编辑不参与版本校验。共享文件与插件目录里的初始模板分开，日常维护应修改共享文件。

Operation details:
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
    returns: 新心情记录；最多保留最近 200 条。

  observe
    args: text、source、why 必填；confidence? 0..1
    returns: candidate 习惯。候选只存档，不会自动注入 Chat。

  promote
    args: ruleId、reason 必填；confirm 必须为 true。
    须先关联证据并在当前 Chat 试行。最近一轮须有明确正面且无明确负面应用反馈；不按收到先后定结论。
    有负面时不自动晋升；仍需试行则复核原因，等本轮结束、获明确同意后用新试行和新应用验证。
    反馈已满则不允许晋升。
    已生效的旧全局习惯可继续读取或撤回，但不能用此命令新增全局习惯。

  attach_evidence
    args: ruleId、scenario（share|help|correction|task）、memoryIds（1–5 个全局观察或经验 ID）。
    可选 practice: {when, action, check}，分别写触发情境、下一句/下一步、自查点。
    已有 practice 的候选若改 scenario，须同时显式提供 practice；原场景补证据可省略。
    草稿经验可关联到候选；开始试行前须已评审且原始来源仍可查。仅保存引用；调用者负责确认已脱敏。

  start_trial
    args: ruleId、reason 必填；confirm 必须为 true；hours? 1–72 整数（默认 24）。
    未过期且证据及其原始来源仍可查时，可用 select 显式查询当前 Chat 的规则。到期可重新试行。

  select
    args: scenario（share|help|correction|task|unknown）。返回 {scenario, rule}，选不到时 rule=null。
    只查当前 Chat 有可用证据的结构化规则，试行优先；不识别聊天内容，不修改学习记录。

  trial_report
    args: ruleId 必填，仅限已绑定当前 Chat 的规则。
    返回最近一轮阶段、当前依据可用性、实际应用登记（定位符、改动）及分开的反馈判断。
    无应用只说未登记；不证明交付、认可，不修改状态，不授权晋升。历史仍可用 read 查。

  applied
    args: ruleId、reference（已发生的回复/行动定位符）、scenario（同规则）必填。
    新登记若规则带 trialId，须传入使用规则时从 select 取得的 trialId，不用登记时新查的编号。
    若有 practice，另需 change，一句脱敏说明实际改了哪一步（不抄正文/凭据）。
    相同 reference 可读取原记录；传入的 trialId 或 change 不得与原记录冲突。未评价时记为 unknown。

  feedback
    args: ruleId、outcome("positive"|"negative"|"unknown")、note 必填；source?。
    已关联证据的规则另需 applicationId；明确正负反馈需 source（该条实际反馈的稳定定位符，不是对话 ID）。
    同一规则中，同一 source、applicationId 和 outcome 重试不新增、不改首次记录；关联或结果冲突则拒绝。
    每条有归属的规则最多 50 条明确反馈，满后拒绝新来源且暂停晋升；未知记录只保留最近 20 条，不挤掉明确反馈。
    returns: 更新后的习惯；不会因单次反馈自动晋升或永久保留。

  retire
    args: ruleId、reason 必填
    returns: retired 习惯，不再作为可用规则返回；手工共享 Markdown 需另行编辑。

兼容操作: chat_turn_prefix（旧记录的显式预览，不自动注入）、system。"""


def _learning(state: dict[str, Any]) -> list[dict[str, Any]]:
    value = state.get("learning")
    if not isinstance(value, list):
        value = []
        state["learning"] = value
    return value


def _rule(state: dict[str, Any], rule_id: Any) -> dict[str, Any]:
    rule_id = bounded_string(rule_id, "ruleId", limit=MAX_ITEM)
    rule = next((item for item in _learning(state) if isinstance(item, dict) and item.get("ruleId") == rule_id), None)
    if rule is None:
        raise ValueError("Learning rule not found")
    return rule


def _confidence(value: Any) -> float:
    if value is None:
        return 0.5
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= float(value) <= 1:
        raise ValueError("confidence must be between 0 and 1")
    return float(value)


SCENARIOS = {"share": "分享", "help": "求助", "correction": "纠正", "task": "任务执行"}
PRACTICE_FIELDS = {"when": 100, "action": 160, "check": 100}


def _practice(value: Any) -> dict[str, str]:
    if not isinstance(value, dict) or value.keys() != PRACTICE_FIELDS.keys():
        raise ValueError("practice must contain exactly when, action and check")
    return {key: safe_state_text(bounded_string(value[key], f"practice.{key}", limit=limit), limit)
            for key, limit in PRACTICE_FIELDS.items()}


def _application_change(value: Any) -> str:
    return safe_state_text(bounded_string(value, "change", limit=200), 200)


def _check_evidence(ids: list[str], *, allow_pending_review: bool = False) -> None:
    # Import lazily: old profiles need no memory read. Memory publishes state atomically.
    from internal.memory import cli as memory
    evidence = c.load_state(memory.PDIR, memory.SEED)
    if not isinstance(evidence, dict) or not isinstance(evidence.get("memories"), list):
        raise ValueError("Memory evidence is unavailable")
    evidence["memories"] = [r for r in evidence["memories"] if isinstance(r, dict)]
    memory.prune(evidence, c.load_config(memory.PDIR))  # snapshot only
    available = {
        r["memoryId"]: r for r in evidence["memories"]
        if isinstance(r.get("memoryId"), str) and r.get("lineId", False) is None
        and r.get("kind") in ("event", "experience") and r.get("status") != "invalidated"
    }
    if not ids or not set(ids) <= available.keys():
        raise ValueError("Memory evidence must be available, global observations or experiences")
    if allow_pending_review:
        return
    derived = [available[item] for item in ids if available[item]["kind"] == "experience"]
    if derived:
        sources = memory.review_sources(evidence["memories"])
        if not all(memory.has_current_review(item, sources) for item in derived):
            raise ValueError("Experience evidence requires a current review with available source records")


def _owned(rule: dict[str, Any], ctx: c.Ctx) -> None:
    if rule.get("ownerAgentId") != ctx.agent_id:
        raise ValueError("Learning rule belongs to another Chat")


def _tracking_agent(ctx: c.Ctx) -> bool:
    return ctx.agent_kind == "chat" or ctx.agent_id.startswith("chat-")


def _owned_rule_available(rule: dict[str, Any], agent_id: str | None, now: int) -> bool:
    if (not agent_id or rule.get("ownerAgentId") != agent_id or rule.get("scenario") not in SCENARIOS
            or rule.get("status") not in ("active", "trial")):
        return False
    if rule["status"] == "trial":
        until = rule.get("trialUntil")
        if type(until) is not int or until <= now or not isinstance(rule.get("trialId"), str) or not rule["trialId"]:
            return False
    return _rule_sources_available(rule)


def _rule_sources_available(rule: dict[str, Any]) -> bool:
    ids = rule.get("memoryIds")
    if (not isinstance(ids, list) or not 1 <= len(ids) <= 5
            or any(not isinstance(item, str) or not item or len(item) > MAX_ITEM for item in ids)):
        return False
    try:
        _check_evidence(ids)
    except (OSError, ValueError, ImportError, TypeError):
        return False
    return True


def _select_practice(state: dict[str, Any], agent_id: str, scenario: str) -> dict[str, Any] | None:
    rules = state.get("learning")
    if scenario == "unknown" or not isinstance(rules, list):
        return None
    now = c.now_ms()
    for status in ("trial", "active"):
        for rule in reversed(rules):
            if (not isinstance(rule, dict) or rule.get("status") != status or rule.get("scenario") != scenario
                    or not isinstance(rule.get("ruleId"), str) or not isinstance(rule.get("text"), str)
                    or not rule["text"].strip() or "practice" not in rule
                    or not _owned_rule_available(rule, agent_id, now)):
                continue
            try:
                practice = _practice(rule["practice"])
            except ValueError:
                continue
            result = {"ruleId": rule["ruleId"], "status": status, "practice": practice,
                      "selectedBy": "chat_scope + explicit_scenario", "evidenceIds": rule["memoryIds"]}
            if rule.get("trialId"):
                result["trialId"] = rule["trialId"]
            return result
    return None


def _explicit_feedback(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [row for row in rows if row.get("applicationId") and row.get("outcome") in ("positive", "negative")]


def _during_trial(row: dict[str, Any], promoted_at: Any) -> bool:
    if "phase" in row:
        return row["phase"] == "trial"
    if promoted_at is None:
        return True
    at = row.get("at")
    # Older records have no phase. Same-millisecond or missing timestamps do not establish precedence.
    return type(at) is int and type(promoted_at) is int and at < promoted_at


def _trial_feedback(rule: dict[str, Any], trial_id: str | None) -> tuple[list, list, dict[str, set[str]]]:
    # No ID means no attributable trial. Post-promotion applications reuse the ID, but are not trials.
    apps = [row for row in rule.get("applications", []) if trial_id and row.get("trialId") == trial_id
            and _during_trial(row, rule.get("promotedAt"))]
    explicit = _explicit_feedback(rule.get("feedback", []))
    by_app: dict[str, set[str]] = {app["applicationId"]: set() for app in apps}
    for row in explicit:
        if row["applicationId"] in by_app:
            by_app[row["applicationId"]].add(row["outcome"])
    return apps, explicit, by_app


def _feedback_gate(status: Any, apps: list, explicit: list, by_app: dict[str, set[str]]) -> str:
    if status != "trial":
        return "not_trial"
    if len(explicit) >= MAX_EXPLICIT_FEEDBACK:
        return "feedback_limit"
    if not apps:
        return "no_application"
    outcomes = set().union(*by_app.values())
    if "negative" in outcomes:
        return "negative_feedback"
    if "positive" in outcomes:
        return "positive_without_negative"
    return "no_explicit_feedback"


def _trial_report(rule: dict[str, Any]) -> dict[str, Any]:
    status = rule.get("status")
    raw_id = rule.get("trialId")
    trial_id = raw_id if isinstance(raw_id, str) and raw_id else None
    until = rule.get("trialUntil") if trial_id else None
    if status == "trial" and trial_id:
        phase = "running" if type(until) is int and until > c.now_ms() else "ended"
    else:
        phase = status if status in ("active", "retired") else "not_started"
    apps, explicit, by_app = _trial_feedback(rule, trial_id)
    result = []
    for app in apps:
        outcomes = by_app[app["applicationId"]]
        verdict = "mixed" if len(outcomes) > 1 else next(iter(outcomes), "unknown")
        result.append({"applicationId": app["applicationId"], "reference": app.get("reference"),
                       "change": app.get("change"), "feedback": verdict})
    return {"ruleId": rule["ruleId"], "scenario": rule.get("scenario"), "phase": phase,
            "trialId": trial_id, "trialUntil": until, "sourcesAvailable": _rule_sources_available(rule),
            "applications": result, "feedbackGate": _feedback_gate(status, apps, explicit, by_app)}


def execute(op: str, args: dict[str, Any], state: dict[str, Any], ctx: c.Ctx) -> Any:
    if op == "read":
        return {**state, "learning": [r for r in _learning(state) if isinstance(r, dict)
                                        and ("ownerAgentId" not in r or r["ownerAgentId"] == ctx.agent_id)]}
    if op == "select":
        scenario = c.one_of(args.get("scenario"), [*SCENARIOS, "unknown"], "scenario")
        return {"scenario": scenario, "rule": _select_practice(state, ctx.agent_id, scenario)
                if _tracking_agent(ctx) else None}
    if op == "trial_report":
        rule = _rule(state, args.get("ruleId"))
        if not rule.get("ownerAgentId"):
            raise ValueError("Trial report requires a Chat-bound rule")
        _owned(rule, ctx)
        return _trial_report(rule)
    if op == "observe":
        now = c.now_ms()
        rule = {
            "ruleId": c.uid("rule"),
            "text": bounded_string(args.get("text"), "text", limit=1000),
            "source": bounded_string(args.get("source"), "source", limit=1000),
            "why": bounded_string(args.get("why"), "why", limit=1000),
            "status": "candidate",
            "confidence": _confidence(args.get("confidence")),
            "observedAt": now,
            "feedback": [],
        }
        learning = _learning(state)
        learning.append(rule)
        # Never silently evict active or trial rules when adding a candidate.
        if len(learning) > 100:
            idx = next((i for i, item in enumerate(learning[:-1])
                        if isinstance(item, dict) and item.get("status") == "retired"), None)
            if idx is None:
                raise ValueError("Learning rule limit reached; retire a rule first")
            del learning[idx]
        return rule
    if op == "attach_evidence":
        rule = _rule(state, args.get("ruleId"))
        if not _tracking_agent(ctx) or rule.get("status") != "candidate":
            raise ValueError("Only a Chat can attach evidence to a candidate")
        if "ownerAgentId" in rule:
            _owned(rule, ctx)
        raw = args.get("memoryIds")
        if not isinstance(raw, list) or not 1 <= len(raw) <= 5:
            raise ValueError("memoryIds must contain 1–5 IDs")
        ids = list(dict.fromkeys(string_list(raw, "memoryIds")))
        _check_evidence(ids, allow_pending_review=True)
        scenario = c.one_of(args.get("scenario"), list(SCENARIOS), "scenario")
        if "practice" in rule and scenario != rule.get("scenario") and "practice" not in args:
            raise ValueError("Changing a structured rule scenario requires practice for the new scenario")
        practice = _practice(args["practice"]) if "practice" in args else None
        rule.update(ownerAgentId=ctx.agent_id, memoryIds=ids, scenario=scenario)
        if practice is not None:
            rule["practice"] = practice
        return rule
    if op == "start_trial":
        rule = _rule(state, args.get("ruleId"))
        _owned(rule, ctx)
        now = c.now_ms()
        eligible = rule.get("status") == "candidate" or (
            rule.get("status") == "trial" and rule.get("trialUntil", 0) <= now
        )
        if args.get("confirm") is not True or not eligible:
            raise ValueError("start_trial requires a candidate or expired trial and confirm=true")
        hours = c.integer_arg(args.get("hours", 24), "hours")
        if not 1 <= hours <= 72:
            raise ValueError("hours must be between 1 and 72")
        if any(isinstance(r, dict) and r.get("ownerAgentId") == ctx.agent_id
               and r.get("status") == "trial" and r.get("trialUntil", 0) > now
               for r in _learning(state)):
            raise ValueError("This Chat already has a running trial")
        _check_evidence(rule.get("memoryIds", []))
        rule.update(status="trial", trialId=c.uid("trial"), trialUntil=now + hours * 3600000,
                    trialReason=bounded_string(args.get("reason"), "reason", limit=1000))
        return rule
    if op == "applied":
        rule = _rule(state, args.get("ruleId"))
        _owned(rule, ctx)
        ref = bounded_string(args.get("reference"), "reference", limit=MAX_ITEM)
        if args.get("scenario") != rule.get("scenario"):
            raise ValueError("Application scenario must match the rule")
        supplied_trial = (bounded_string(args["trialId"], "trialId", limit=MAX_ITEM)
                          if "trialId" in args else None)
        items = rule.get("applications", [])
        if prior := next((a for a in items if a.get("reference") == ref), None):
            if supplied_trial is not None and prior.get("trialId") != supplied_trial:
                raise ValueError("Application reference belongs to a different trialId")
            if "change" in args and prior.get("change") != _application_change(args["change"]):
                raise ValueError("Application reference already has a different change")
            return prior
        if rule.get("status") not in ("trial", "active") or (
            rule["status"] == "trial" and rule.get("trialUntil", 0) <= c.now_ms()
        ):
            raise ValueError("Rule is not currently in use")
        trial_id = rule.get("trialId")
        if (rule["status"] == "trial" and not trial_id) or supplied_trial != trial_id:
            raise ValueError("New application must match the trialId shown when the rule was used")
        _check_evidence(rule.get("memoryIds", []))
        if len(items) >= 50:
            raise ValueError("Application limit reached")
        item = {"applicationId": c.uid("application"), "reference": ref, "trialId": trial_id,
                "at": c.now_ms(), "phase": rule["status"], "outcome": "unknown"}
        if "practice" in rule or "change" in args:
            item["change"] = _application_change(args.get("change"))
        items.append(item)
        rule["applications"] = items
        return item
    if op == "promote":
        if args.get("confirm") is not True:
            raise ValueError("promote requires confirm=true")
        rule = _rule(state, args.get("ruleId"))
        if rule.get("status") == "retired":
            raise ValueError("Cannot promote a retired rule")
        if not rule.get("ownerAgentId"):
            raise ValueError("Promotion requires a Chat-bound rule; attach evidence to the candidate first")
        _owned(rule, ctx)
        _check_evidence(rule.get("memoryIds", []))
        apps, explicit, by_app = _trial_feedback(rule, rule.get("trialId"))
        gate = _feedback_gate(rule.get("status"), apps, explicit, by_app)
        if gate == "feedback_limit":
            raise ValueError("Explicit feedback limit reached; cannot promote")
        if gate == "negative_feedback":
            raise ValueError("Current trial has negative feedback; review it before starting a new confirmed trial")
        if gate != "positive_without_negative":
            raise ValueError("Promotion requires a trial and positive explicit application feedback")
        reason = bounded_string(args.get("reason"), "reason", limit=1000)
        rule.update(status="active", promotedAt=c.now_ms(), promotionReason=reason)
        return rule
    if op == "feedback":
        rule = _rule(state, args.get("ruleId"))
        outcome = args.get("outcome")
        if outcome not in ("positive", "negative", "unknown"):
            raise ValueError("outcome must be positive, negative, or unknown")
        item = {
            "at": c.now_ms(),
            "outcome": outcome,
            "note": bounded_string(args.get("note"), "note", limit=1000),
        }
        if args.get("source") is not None:
            item["source"] = bounded_string(args["source"], "source", limit=1000)
        if "ownerAgentId" not in rule:
            # Preserve the legacy unbound log; it cannot be used to promote a rule.
            rule["feedback"] = [*rule.get("feedback", []), item][-MAX_UNKNOWN_FEEDBACK:]
            return rule
        _owned(rule, ctx)
        application = next((a for a in rule.get("applications", [])
                            if a["applicationId"] == args.get("applicationId")), None)
        if application is None:
            raise ValueError("Application not found")
        item["applicationId"] = application["applicationId"]
        rows = rule.get("feedback", [])
        if outcome != "unknown":
            if not item.get("source"):
                raise ValueError("Explicit feedback requires a source")
            explicit = _explicit_feedback(rows)
            same_source = [row for row in explicit if row.get("source") == item["source"]]
            if same_source:
                if any((row.get("applicationId"), row.get("outcome")) != (item["applicationId"], outcome)
                       for row in same_source):
                    raise ValueError("Feedback source already has a different application or outcome")
                return rule  # A retry neither moves the evidence nor overwrites the app's later outcome.
            if len(explicit) >= MAX_EXPLICIT_FEEDBACK:
                raise ValueError("Explicit feedback limit reached")
            application["outcome"] = outcome
        else:
            unknown = [i for i, row in enumerate(rows) if row.get("outcome") == "unknown"]
            if len(unknown) >= MAX_UNKNOWN_FEEDBACK:
                remove = set(unknown[:len(unknown) - MAX_UNKNOWN_FEEDBACK + 1])
                rows = [row for i, row in enumerate(rows) if i not in remove]
        rule["feedback"] = [*rows, item]
        return rule
    if op == "retire":
        rule = _rule(state, args.get("ruleId"))
        if "ownerAgentId" in rule:
            _owned(rule, ctx)
        rule["status"] = "retired"
        rule["retiredAt"] = c.now_ms()
        rule["retireReason"] = bounded_string(args.get("reason"), "reason", limit=1000)
        return rule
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


def chat_turn_prefix_payload(state: dict[str, Any], agent_id: str | None = None) -> str:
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
    active_rules, trial_rules = [], []
    now = c.now_ms()
    for item in reversed(state["learning"]) if isinstance(state.get("learning"), list) else []:
        if not isinstance(item, dict) or not isinstance(item.get("text"), str) or not item["text"].strip():
            continue
        status = item.get("status")
        if (status not in ("active", "trial") or (status == "active" and len(active_rules) == 3)
                or (status == "trial" and trial_rules)):
            continue
        if "ownerAgentId" in item:
            if not _owned_rule_available(item, agent_id, now):
                continue  # Missing evidence fails closed; normal Chat remains available.
        elif status != "active":
            continue
        if "practice" in item:
            if "ownerAgentId" not in item or not isinstance(item.get("ruleId"), str):
                continue
            try:
                practice = _practice(item["practice"])
            except ValueError:
                continue
            item = {**item, "practice": practice}
        (trial_rules if status == "trial" else active_rules).append(item)
    for title, rules in (("交流习惯", reversed(active_rules)), ("限时试行习惯", trial_rules)):
        rules = list(rules)
        if rules:
            lines.extend(["", title + "（只在匹配场景使用；当前请求优先）："])
        for item in rules:
            label = SCENARIOS.get(item.get("scenario"))
            rule_id = safe_state_text(item.get("ruleId"), 80)
            trial_id = safe_state_text(item.get("trialId"), 80)
            identity = f"{rule_id}，trialId={trial_id}" if trial_id else rule_id
            if "practice" not in item:
                suffix = f"（{identity}）" if trial_id and "ownerAgentId" in item else ""
                lines.append("- " + (f"{label}：" if label else "") + safe_state_text(item["text"], 500) + suffix)
                continue
            practice = item["practice"]
            lines.append(f"- {label}｜遇到：{practice['when']} → 下一句/步：{practice['action']}；"
                         f"自查：{practice['check']}（{identity}）")
    if any("practice" in item for item in active_rules + trial_rules):
        lines.append("提示出现不等于用过；只在真实用了之后用 persona applied 登记产物定位符和 change。回放不登记，未获反馈为未知。")
    if any(item.get("trialId") and "ownerAgentId" in item for item in active_rules + trial_rules):
        lines.append("登记真实应用时，带上使用这条规则时看到的 trialId；不要换成后来开启的试行编号。")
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
        with c.state_lock(PDIR):
            state = c.load_state(PDIR, SEED)
        if not isinstance(state, dict):
            state = json.loads(json.dumps(SEED))
        text = chat_turn_prefix_payload(state, (c.current_agent() or {}).get("id"))
        if text:
            print(text)
        return 0
    no_write = (lambda _state: None) if argv and argv[0] in ("select", "trial_report") else None
    return c.run_domain(PLUGIN, PDIR, SEED, OPS, execute, system, extra_help=HELP_EXTRA, persist=no_write)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
