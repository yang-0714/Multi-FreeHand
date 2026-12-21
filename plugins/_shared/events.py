"""插件更新事件：与业务状态一起提交，只返回元数据和可查询的资源编号。"""

from __future__ import annotations

import json
from typing import Any

from . import common as c

def retention_limit() -> int:
    # CLI plugins can run without importing the host package.
    value = c.read_json(c.home() / "config.json", {}).get("pluginEvents", {}).get("retain", 10000)
    if type(value) is not int or value <= 0:
        raise ValueError("pluginEvents.retain must be a positive integer")
    return value


def append(state: dict, *, actor: str, kind: str, resource: str, audience: dict) -> None:
    sequence = state.get("eventSequence", 0) + 1
    state["eventSequence"] = sequence
    state.setdefault("events", []).append({
        "id": c.uid("event"), "seq": sequence, "at": c.now_ms(),
        "actor": actor, "type": kind, "resourceId": resource, "audience": audience,
    })
    state["events"] = state["events"][-retention_limit():]


def read(state: dict, agent: dict) -> dict[str, Any]:
    result = []
    for event in state.get("events", []):
        audience = event.get("audience", {})
        visible = (
            ("lineId" in audience and audience["lineId"] in (None, agent.get("id")))
            or (agent.get("kind") == "chat" and audience.get("channel")
                and audience.get("channel") == agent.get("channel")
                and audience.get("account") == agent.get("account"))
        )
        if visible:
            result.append({k: event[k] for k in ("id", "seq", "at", "actor", "type", "resourceId")})
    return {"events": result}


def run(plugin: str, pdir, seed) -> int:
    ctx, data = c.read_agent_input(c.Ctx(plugin, pdir))
    # 降低保留上限在下次读取时生效；查询不消费事件。
    with c.state_lock(pdir):
        state = c.load_state(pdir, seed)
        limit = retention_limit()
        if len(state.get("events", [])) > limit:
            state["events"] = state["events"][-limit:]
            c.write_json(c.state_path(pdir), state)
        result = read(state, ctx.agent or {})
    print(json.dumps(result, ensure_ascii=False))
    return 0
