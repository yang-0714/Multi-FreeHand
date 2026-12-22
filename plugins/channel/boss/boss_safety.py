"""Boss 渠道风控：敏感话题确定性分类与发送配额/节奏策略。"""
from __future__ import annotations

import re
import time
from typing import Any

HARD_MAX_DAILY_SENDS = 80
DEFAULT_MAX_DAILY_SENDS = 40
DEFAULT_MIN_SEND_INTERVAL_MS = 4000
DEFAULT_MAX_SEND_INTERVAL_MS = 8000

# 与 dsh-boss-job 0.8.1 的 HANDOFF_RULES 对齐；命中后需要人工接管决策。
HANDOFF_RULES = (
    {
        "category": "interview",
        "label": "面试邀约/时间确认",
        "re": re.compile(r"面试|约面|约个时间|视频面|线上面|现场面|初试|复试|终面|腾讯会议|飞书会议|钉钉会议|几点方便|什么时候方便|安排.{0,4}面"),
    },
    {
        "category": "salary",
        "label": "具体薪资/Offer谈判",
        "re": re.compile(r"期望薪资|薪资范围|目前薪资|上家薪资|薪资结构|年包|税前|底薪多少|提成多少|流水|offer|谈薪|降薪|薪资能接受", re.IGNORECASE),
    },
    {
        "category": "contact_or_privacy",
        "label": "交换隐私联系方式/敏感信息",
        "re": re.compile(r"微信号|加微信|加个微信|加你微信|换微信|手机号|留个电话|电话联系|方便电话|婚育|结婚|生孩子|背调|身份证"),
    },
    {
        "category": "contract_or_schedule",
        "label": "工作制/合同/外包底线确认",
        "re": re.compile(r"接受单休|接受大小周|经常加班|能接受出差|驻场|劳务派遣|外包合同|试用期打折|最低基数"),
    },
    {
        "category": "rejection",
        "label": "明确不合适/已招满",
        "re": re.compile(r"不太合适|暂不合适|暂不匹配|已招满|岗位已关闭|停止招聘|感谢关注|不太符合"),
    },
)


def classify_sensitive(text: Any) -> dict[str, Any] | None:
    """返回敏感话题分类；常规文本返回 None。"""
    if not isinstance(text, str):
        return None
    raw = text.strip()
    if not raw:
        return None
    matched = [rule for rule in HANDOFF_RULES if rule["re"].search(raw)]
    if not matched:
        return None
    first = matched[0]
    return {
        "category": first["category"],
        "label": first["label"],
        "labels": [rule["label"] for rule in matched],
        "needsHuman": True,
    }


def _int_option(section: Any, key: str, default: int, minimum: int, maximum: int) -> int:
    if not isinstance(section, dict):
        return default
    value = section.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    try:
        return max(minimum, min(maximum, int(value)))
    except (OverflowError, ValueError):
        return default


def send_policy(config: dict[str, Any]) -> dict[str, int]:
    """读取并夹紧账号的发送风控配置。"""
    safety = config.get("safety") if isinstance(config.get("safety"), dict) else {}
    max_daily = _int_option(safety, "maxDailySends", DEFAULT_MAX_DAILY_SENDS, 1, HARD_MAX_DAILY_SENDS)
    min_ms = _int_option(safety, "minSendIntervalMs", DEFAULT_MIN_SEND_INTERVAL_MS, 0, 600000)
    max_ms = _int_option(safety, "maxSendIntervalMs", DEFAULT_MAX_SEND_INTERVAL_MS, min_ms, 600000)
    if max_ms < min_ms:
        max_ms = min_ms
    return {"maxDailySends": max_daily, "minSendIntervalMs": min_ms, "maxSendIntervalMs": max_ms}


def day_key(now_ms: int) -> str:
    """Boss 业务按北京时间（UTC+8）切日。"""
    return time.strftime("%Y-%m-%d", time.gmtime(now_ms / 1000 + 8 * 3600))
