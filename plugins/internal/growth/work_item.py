"""A bounded, explicit next-action projection for Growth work.

This module only projects work already armed by an explicit Growth operation. It
never turns a metric, receipt, or feedback record into a task by itself.
"""
from __future__ import annotations

import re
from typing import Any

WORK_ID = re.compile(r"work-[0-9a-f]{32}\Z")
MAX_FIELD = 240


def _field(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or len(value) > MAX_FIELD or "\n" in value or "\r" in value:
        return None
    return value


def from_endings(item: Any) -> dict[str, str] | None:
    """Build exactly one work item from one still-ready endings comparison."""
    if not isinstance(item, dict) or item.get("status") != "ready":
        return None
    work_id = item.get("workId")
    if not isinstance(work_id, str) or not WORK_ID.fullmatch(work_id):
        return None
    try:
        baseline = item["baselineSha256"]
        source_turn = item["sourceTurn"]
    except KeyError:
        return None
    if (not isinstance(baseline, str) or not re.fullmatch(r"[0-9a-f]{64}", baseline)
            or type(source_turn) is not int or source_turn < 1):
        return None
    return {
        "goal": "核对已登记的六渠道收尾变化，确认是否仍有需要推进的动作",
        "one_step": f"运行 growth finish_endings_comparison {{\"workId\":\"{work_id}\"}}",
        "artifact": "按渠道记录两份收尾截面的可核变化；工具返回 status=completed",
        "source": f"growth.endingsWork:{work_id};baseline={baseline};sourceTurn={source_turn}",
    }


def render(item: dict[str, str]) -> str:
    """Render all four fields without adding unbounded runtime text."""
    if set(item) != {"goal", "one_step", "artifact", "source"}:
        raise ValueError("work item must contain exactly goal, one_step, artifact, source")
    if any(_field(item[key]) != item[key] for key in item):
        raise ValueError("work item fields are invalid")
    return ("## 成长链路：唯一待办\n"
            f"目标：{item['goal']}\n"
            f"一步：{item['one_step']}\n"
            f"验收物：{item['artifact']}\n"
            f"来源：{item['source']}\n"
            "仅此一项；工具回执不等于结果或反馈。")
