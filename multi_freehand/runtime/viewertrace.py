"""Assemble the generic viewer snapshot, steps, and step contexts from Multi-FreeHand state."""

from __future__ import annotations

import json
import os
import time
from bisect import bisect_right
from pathlib import Path
from typing import Any

from . import calltrace, config as cfg, platform_compat


def agent_running(home: Path, agent_id: str) -> bool:
    path = cfg.running_path(home, agent_id)
    try:
        marker = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    pid = marker.get("pid") if isinstance(marker, dict) else None
    if not isinstance(pid, int) or pid <= 0:
        return False
    return platform_compat.pid_alive(pid)


def _ms(value: Any) -> int:
    if isinstance(value, (int, float)):
        return int(value * 1000) if value < 1e12 else int(value)
    return 0


def _estimate(value: Any) -> int:
    raw = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return max(0, round(len(raw) / 4))


def _content_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "".join(_content_text(part) for part in value)
    if isinstance(value, dict):
        if isinstance(value.get("text"), str):
            return value["text"]
        if isinstance(value.get("content"), (str, list)):
            return _content_text(value["content"])
        if isinstance(value.get("output"), (str, list)):
            return _content_text(value["output"])
        if isinstance(value.get("refusal"), str):
            return value["refusal"]
    return ""


def _usage_to_viewer(usage: Any) -> dict[str, Any] | None:
    if not isinstance(usage, dict):
        return None
    details = usage.get("input_tokens_details") or {}
    cache_read = max(0, int(details.get("cached_tokens") or 0))
    cache_write = max(0, int(details.get("cache_write_tokens") or 0))
    raw_input = max(0, int(usage.get("input_tokens") or 0))
    # Provider input_tokens already includes cached and cache-written tokens; keep only ordinary input here so
    # the viewer's cached + cache-write + input breakdown does not count cache writes twice.
    input_tokens = max(0, raw_input - cache_read - cache_write)
    output_tokens = max(0, int(usage.get("output_tokens") or 0))
    total = usage.get("total_tokens")
    if not isinstance(total, (int, float)):
        total = input_tokens + cache_read + cache_write + output_tokens
    return {
        "inputTokens": input_tokens,
        "outputTokens": output_tokens,
        "totalTokens": int(total),
        "cacheReadTokens": cache_read,
        "cacheWriteTokens": cache_write,
    }


def parse_turns(events: list[dict[str, Any]], agent_id: str) -> list[dict[str, Any]]:
    turns: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for event in events:
        kind = event.get("kind")
        ts = event.get("ts")
        ts_ms = _ms(ts)
        if kind == "turn_start":
            if current is not None and current["end_ms"] is None:
                current["end_ms"] = ts_ms or current["last_ts_ms"]
                current["raw_status"] = "error"
                current["error"] = current.get("error") or "interrupted"
                current["summary"] = current["summary"] or "interrupted"
            number = event.get("turn")
            if not isinstance(number, int):
                number = len(turns) + 1
            turn = {
                "id": f"{agent_id}:t{len(turns) + 1}",
                "number": number,
                "start_ms": ts_ms,
                "end_ms": None,
                "raw_status": None,
                "summary": "",
                "error": None,
                "inputs": event.get("inputs") if isinstance(event.get("inputs"), list) else [],
                "tool_ends": [],
                "last_ts_ms": ts_ms,
            }
            turns.append(turn)
            current = turn
        elif kind == "turn_end":
            number = event.get("turn")
            target = None
            if current is not None and (number is None or current["number"] == number):
                target = current
            else:
                for candidate in reversed(turns):
                    if candidate["end_ms"] is None and (number is None or candidate["number"] == number):
                        target = candidate
                        break
            if target is None and turns:
                target = turns[-1]
            if target is not None:
                target["end_ms"] = ts_ms
                target["raw_status"] = event.get("status") or "done"
                target["summary"] = str(event.get("summary") or "")
                if target["raw_status"] == "error":
                    target["error"] = target["summary"] or "error"
            current = None
        elif kind == "tool_end":
            target = current if current is not None else (turns[-1] if turns else None)
            if target is not None:
                target["tool_ends"].append(
                    {"ts_ms": ts_ms, "tool": event.get("tool"), "result": event.get("result") or ""}
                )
        elif kind == "error":
            target = current if current is not None else (turns[-1] if turns else None)
            if target is not None and target["end_ms"] is None:
                target["end_ms"] = ts_ms
                target["raw_status"] = "error"
                target["error"] = str(event.get("error") or event.get("message") or "error")
                target["summary"] = target["error"]
                current = None
        if current is not None and ts_ms:
            current["last_ts_ms"] = max(current["last_ts_ms"], ts_ms)
    return turns


def _turn_status(turn: dict[str, Any], running: bool) -> str:
    if turn["end_ms"] is None:
        return "running" if running else "failed"
    raw = str(turn.get("raw_status") or "")
    if raw in ("replied", "done", "completed"):
        return "completed"
    if raw in ("error", "context_full", "stopped_usage_limit", "stopped_refusal"):
        return "failed"
    if raw.startswith("stopped_"):
        return "canceled"
    return "completed"


def _turn_trigger(inputs: list[Any]) -> dict[str, Any]:
    source = ""
    for item in inputs:
        if isinstance(item, dict) and isinstance(item.get("source"), str) and item["source"]:
            source = item["source"]
            break
    return {"type": "external" if inputs else "internal", "source": source}


def _delivery_text(delivery: Any) -> str:
    if not isinstance(delivery, dict):
        return ""
    message = delivery.get("message")
    if not isinstance(message, dict):
        return ""
    if isinstance(message.get("text"), str) and not any(
        k not in ("text", "type", "conversation_id") for k in message
    ):
        return message["text"]
    return json.dumps(message, ensure_ascii=False)


def _context_window(home: Path, session_root: Path) -> int | None:
    for path in (session_root / "config.json", cfg.config_path(home)):
        data = cfg.read_json(path, {})
        if not isinstance(data, dict):
            continue
        value = data.get("context_window")
        if isinstance(value, (int, float)) and value > 0:
            return int(value)
    return None


def _response_record(reader: calltrace.Reader, n: int) -> dict[str, Any] | None:
    records = reader.responses.get(n) or []
    for record in reversed(records):
        if record.get("ok"):
            return record
    return records[-1] if records else None


def response_info(output: Any) -> dict[str, Any]:
    blocks: list[dict[str, Any]] = []
    calls: list[dict[str, Any]] = []
    text = ""
    reasoning = ""

    def add_text(value: str) -> None:
        nonlocal text
        if not value:
            return
        text += value
        blocks.append({"type": "text", "text": value})

    def add_reasoning(value: str) -> None:
        nonlocal reasoning
        if not value:
            return
        reasoning += value
        blocks.append({"type": "reasoning", "text": value})

    def add_call(call_id: Any, name: Any, arguments: Any) -> None:
        args = arguments if isinstance(arguments, str) else json.dumps(arguments or {}, ensure_ascii=False)
        call: dict[str, Any] = {"name": str(name or ""), "arguments": args}
        if isinstance(call_id, str) and call_id:
            call["id"] = call_id
        calls.append(call)
        blocks.append({"type": "tool-call", **call})

    if isinstance(output, dict):
        raw_reasoning = output.get("reasoning_content") or output.get("reasoning")
        if isinstance(raw_reasoning, str):
            add_reasoning(raw_reasoning)
        content = output.get("content")
        if isinstance(content, str):
            add_text(content)
        elif isinstance(content, list):
            for part in content:
                if not isinstance(part, dict):
                    continue
                if part.get("type") in ("text", "output_text", "input_text"):
                    add_text(str(part.get("text") or ""))
                elif part.get("type") == "refusal":
                    add_text(str(part.get("refusal") or ""))
        for entry in output.get("tool_calls") or []:
            if not isinstance(entry, dict):
                continue
            function = entry.get("function") if isinstance(entry.get("function"), dict) else {}
            add_call(entry.get("id"), function.get("name"), function.get("arguments"))
    elif isinstance(output, list):
        for item in output:
            if not isinstance(item, dict):
                continue
            kind = item.get("type")
            if kind == "message":
                content = item.get("content")
                if isinstance(content, str):
                    add_text(content)
                elif isinstance(content, list):
                    for part in content:
                        if not isinstance(part, dict):
                            continue
                        if isinstance(part.get("text"), str):
                            add_text(part["text"])
                        elif isinstance(part.get("refusal"), str):
                            add_text(part["refusal"])
            elif kind == "function_call":
                add_call(item.get("call_id"), item.get("name"), item.get("arguments") or "{}")
            elif kind == "reasoning":
                chunks: list[str] = []
                for key in ("summary", "content"):
                    value = item.get(key)
                    if isinstance(value, list):
                        for part in value:
                            if isinstance(part, dict) and isinstance(part.get("text"), str):
                                chunks.append(part["text"])
                    elif isinstance(value, str):
                        chunks.append(value)
                add_reasoning("\n".join(chunks))
            elif kind == "text":
                add_text(str(item.get("text") or ""))
            elif kind == "tool_use":
                add_call(item.get("id"), item.get("name"), item.get("input") or {})
            elif kind == "thinking":
                add_reasoning(str(item.get("thinking") or item.get("text") or ""))
            elif kind == "redacted_thinking":
                add_reasoning("[redacted thinking]")
    return {"text": text, "reasoning": reasoning, "blocks": blocks, "calls": calls}


def _item_tool_outputs(key, item):
    if not isinstance(item, dict):
        return
    if key == "input" and item.get("type") == "function_call_output":
        call_id = item.get("call_id")
        if isinstance(call_id, str) and call_id:
            yield call_id, _content_text(item.get("output"))
    if key == "messages":
        if item.get("role") == "tool" and isinstance(item.get("tool_call_id"), str):
            yield item["tool_call_id"], _content_text(item.get("content"))
        if isinstance(item.get("content"), list):
            for block in item["content"]:
                if isinstance(block, dict) and block.get("type") == "tool_result" and isinstance(block.get("tool_use_id"), str):
                    yield block["tool_use_id"], _content_text(block.get("content"))


def _collect_tool_outputs(reader: calltrace.Reader) -> dict[str, list[tuple[int, str]]]:
    outputs: dict[str, list[tuple[int, str]]] = {}
    retained = []
    previous_key = None
    for n in sorted(reader.requests):
        rec = reader.requests[n]
        key = rec["key"]
        frame = reader.blobs.get(rec["frame"])
        if (key not in ("input", "messages") or not isinstance(frame, dict)
                or any(isinstance(frame.get(k), list) for k in ("input", "messages"))
                or rec.get("cache_points")):
            previous_key = None
            try:
                body = reader.body(n)
            except Exception:  # 损坏的历史请求不参与结果匹配。
                continue
            for field in ("input", "messages"):
                if not isinstance(body.get(field), list):
                    continue
                for item in body[field]:
                    for call_id, text in _item_tool_outputs(field, item):
                        outputs.setdefault(call_id, []).append((n, text))
            continue
        # keep 指向上一请求的相同前缀，只需解析替换或新增的 item。
        keep = len(rec["list"]) - len(rec["add"]) if key == previous_key else 0
        while retained and retained[-1][0] >= keep:
            retained.pop()
        try:
            for i, h in enumerate(rec["list"][keep:], keep):
                for cid, text in _item_tool_outputs(key, reader.blobs[h]):
                    retained.append((i, cid, text))
        except KeyError:
            previous_key = None
            continue
        previous_key = key
        for _, call_id, text in retained:
            outputs.setdefault(call_id, []).append((n, text))
    return outputs


def _result_for(outputs: dict[str, list[tuple[int, str]]], call_id: str, n: int) -> tuple[int, str] | None:
    for request_n, value in outputs.get(call_id, []):
        if request_n > n:
            return request_n, value
    return None


def _request_raw_items(body: dict[str, Any], key: str) -> tuple[list[Any], int]:
    if key == "input":
        items = list(body.get("input") or [])
        stripped = 1 if items and isinstance(items[0], dict) and items[0].get("role") == "developer" else 0
        return items, stripped
    if key == "items":
        return list(body.get("items") or []), 0
    if "system" in body:
        return list(body.get("messages") or []), 0
    items = list(body.get("messages") or [])
    stripped = 1 if items and isinstance(items[0], dict) and items[0].get("role") == "system" else 0
    return items, stripped


def _block_kind(block: dict[str, Any]) -> str:
    kind = block.get("type")
    if kind == "tool-call":
        return "call"
    if kind == "reasoning":
        return "reasoning"
    return "text"


def _block_groups(blocks: list[dict[str, Any]]) -> list[tuple[str, list[dict[str, Any]]]]:
    groups: list[tuple[str, list[dict[str, Any]]]] = []
    for block in blocks:
        kind = _block_kind(block)
        if groups and groups[-1][0] == kind:
            groups[-1][1].append(block)
        else:
            groups.append((kind, [block]))
    return groups


def _segments_from_items(
    raw_items: list[Any], start: int, prefix: str, anthropic: bool
) -> list[dict[str, Any]]:
    segments: list[dict[str, Any]] = []
    for item in raw_items[start:]:
        role, source, blocks = _item_blocks(item, anthropic)
        if not blocks:
            continue
        groups = _block_groups(blocks) if role == "assistant" else [("", blocks)]
        for kind, group in groups:
            segment: dict[str, Any] = {
                "key": f"{prefix}:{len(segments)}",
                "label": f"#{len(segments) + 1} · {role}",
                "role": role,
                "source": source,
                "tokens": max(1, _estimate(group)),
                "content": list(group),
            }
            if kind:
                segment["kind"] = kind
            segments.append(segment)
    return segments


def _turn_segments(
    reader: calltrace.Reader,
    n: int,
    body: dict[str, Any],
    key: str,
    anthropic: bool,
    turns: list[dict[str, Any]] | None,
    turn_id: str | None,
) -> list[dict[str, Any]]:
    """Items added to the request context during the current turn, up to this step."""
    raw_items, stripped = _request_raw_items(body, key)
    base = next((i for i in reversed(range(len(raw_items)))
                 if isinstance(raw_items[i], dict)
                 and _content_text(raw_items[i].get("content")).startswith("[harness] turn prefix")), None)
    if base is None:
        # 没有轮次标记时，只使用实际 turn 开始前的请求定位增量。
        turn = next((t for t in turns or [] if t["id"] == turn_id), None)
        if not turn:
            return []
        previous = next((reader.requests[k] for k in sorted(reader.requests, reverse=True)
                         if k < n and _ms(reader.requests[k]["ts"]) < turn["start_ms"]), {})
        base = 0
        for old, current in zip(previous.get("list", []), reader.requests[n]["list"]):
            if old != current:
                break
            base += 1
        base = next((i for i in range(base, len(raw_items)) if isinstance(raw_items[i], dict)
                     and raw_items[i].get("role") in ("user", "developer")), base)
    return _segments_from_items(raw_items, max(base, stripped), "turn", anthropic)


def _step_groups(reader: calltrace.Reader) -> dict[str | int, list[int]]:
    groups: dict[str | int, list[int]] = {}
    for n in sorted(reader.requests):
        key = reader.requests[n]["step"]
        groups.setdefault(key, []).append(n)
    return groups


def _step_attempt(reader: calltrace.Reader, attempts: list[int]) -> int:
    for n in attempts:
        response = _response_record(reader, n)
        if response is not None and response.get("ok"):
            return n
    for n in reversed(attempts):
        if _response_record(reader, n) is not None:
            return n
    return attempts[-1]


def _step_input_segments(
    reader: calltrace.Reader, record: dict[str, Any], anthropic: bool
) -> list[dict[str, Any]]:
    segments: list[dict[str, Any]] = []

    def append(role: str, source: str, blocks: list[dict[str, Any]], label_role: str) -> None:
        groups = _block_groups(blocks) if role == "assistant" else [("", blocks)]
        for kind, group in groups:
            segment: dict[str, Any] = {
                "key": f"step:{len(segments)}",
                "label": f"#{len(segments) + 1} · {label_role}",
                "role": role,
                "source": source,
                "tokens": max(1, _estimate(group)),
                "content": list(group),
            }
            if kind:
                segment["kind"] = kind
            segments.append(segment)

    for field, runtime in (("hints", True), ("inputs", False)):
        for value in record.get(field) or []:
            item = reader.blobs.get(value) if isinstance(value, str) else value
            if runtime:
                if isinstance(item, dict):
                    _, _, blocks = _item_blocks(item, anthropic)
                elif isinstance(item, str):
                    blocks = [{"type": "text", "text": item}]
                else:
                    continue
                if blocks:
                    append("developer", "runtime", blocks, "developer")
            else:
                role, source, blocks = _item_blocks(item, anthropic)
                if blocks:
                    append(role, source, blocks, role)
    return segments


def _step_result_segments(reader: calltrace.Reader, step: int) -> list[dict[str, Any]]:
    segments: list[dict[str, Any]] = []
    for call_id, text in reader.step_results(step):
        block = {"type": "text", "text": text}
        segments.append(
            {
                "key": f"result:{len(segments)}",
                "label": "工具结果",
                "role": "tool",
                "source": call_id,
                "tokens": max(1, _estimate([block])),
                "content": [block],
            }
        )
    return segments


def _order_step_segments(segments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Order a step's context as runtime hints, other inputs, model output, then tool results."""
    ordered = sorted(
        segments,
        key=lambda segment: (
            2
            if segment.get("output")
            else 0
            if segment.get("role") == "developer"
            else 3
            if segment.get("role") == "tool"
            else 1
        ),
    )
    index = 0
    for segment in ordered:
        if str(segment.get("key") or "").startswith("step:"):
            index += 1
            segment["label"] = f"#{index} · {segment.get('role')}"
    return ordered


def _request_segments(body: dict[str, Any], key: str) -> tuple[str, list[dict[str, Any]], Any]:
    items, stripped = _request_raw_items(body, key)
    if stripped:
        system = _content_text(items[0].get("content"))
    elif key == "items":
        system = _content_text(body.get("prompt"))
    else:
        system = _content_text(body.get("system"))
    return system, items[stripped:], body.get("tools") or []


def _item_blocks(item: Any, anthropic: bool) -> tuple[str, str, list[dict[str, Any]]]:
    blocks: list[dict[str, Any]] = []
    if not isinstance(item, dict):
        return "user", "", blocks
    role = str(item.get("role") or "user")
    source = ""
    if anthropic:
        content = item.get("content")
        if isinstance(content, str):
            blocks.append({"type": "text", "text": content})
        elif isinstance(content, list):
            only_results = True
            for block in content:
                if not isinstance(block, dict):
                    continue
                kind = block.get("type")
                if kind == "text":
                    only_results = False
                    blocks.append({"type": "text", "text": str(block.get("text") or "")})
                elif kind == "thinking":
                    blocks.append({"type": "reasoning", "text": str(block.get("thinking") or "")})
                elif kind == "redacted_thinking":
                    blocks.append({"type": "reasoning", "text": "[redacted thinking]"})
                elif kind == "tool_use":
                    only_results = False
                    blocks.append(
                        {
                            "type": "tool-call",
                            "name": str(block.get("name") or ""),
                            "arguments": json.dumps(block.get("input") or {}, ensure_ascii=False),
                            "id": block.get("id") or "",
                        }
                    )
                elif kind == "tool_result":
                    blocks.append({"type": "text", "text": _content_text(block.get("content"))})
                else:
                    only_results = False
            if only_results:
                role = "tool"
        return role, source, blocks

    kind = item.get("type")
    if kind == "message":
        role = str(item.get("role") or "user")
        content = item.get("content")
        if isinstance(content, str):
            blocks.append({"type": "text", "text": content})
        elif isinstance(content, list):
            for part in content:
                if not isinstance(part, dict):
                    continue
                if part.get("type") in ("input_image", "image_url", "image"):
                    blocks.append({"type": "text", "text": "[image]"})
                elif part.get("type") == "refusal":
                    blocks.append({"type": "text", "text": str(part.get("refusal") or "")})
                elif isinstance(part.get("text"), str):
                    blocks.append({"type": "text", "text": part["text"]})
        return role, source, blocks
    if not anthropic and kind == "function_call":
        return (
            "assistant",
            "model",
            [
                {
                    "type": "tool-call",
                    "name": str(item.get("name") or ""),
                    "arguments": str(item.get("arguments") or "{}"),
                    "id": item.get("call_id") or "",
                }
            ],
        )
    if not anthropic and kind == "function_call_output":
        return "tool", str(item.get("call_id") or "tool"), [{"type": "text", "text": _content_text(item.get("output"))}]
    if not anthropic and kind == "reasoning":
        chunks: list[str] = []
        for field in ("summary", "content"):
            value = item.get(field)
            if isinstance(value, list):
                for part in value:
                    if isinstance(part, dict) and isinstance(part.get("text"), str):
                        chunks.append(part["text"])
            elif isinstance(value, str):
                chunks.append(value)
        return "assistant", "reasoning", [{"type": "reasoning", "text": "\n".join(chunks)}]

    # Chat completions message.
    raw_reasoning = item.get("reasoning_content") or item.get("reasoning")
    if isinstance(raw_reasoning, str) and raw_reasoning:
        blocks.append({"type": "reasoning", "text": raw_reasoning})
    content = item.get("content")
    if isinstance(content, str) and content:
        blocks.append({"type": "text", "text": content})
    elif isinstance(content, list):
        for part in content:
            if not isinstance(part, dict):
                continue
            if part.get("type") in ("image_url", "input_image", "image"):
                blocks.append({"type": "text", "text": "[image]"})
            elif isinstance(part.get("text"), str):
                blocks.append({"type": "text", "text": part["text"]})
    for entry in item.get("tool_calls") or []:
        if not isinstance(entry, dict):
            continue
        function = entry.get("function") if isinstance(entry.get("function"), dict) else {}
        blocks.append(
            {
                "type": "tool-call",
                "name": str(function.get("name") or ""),
                "arguments": str(function.get("arguments") or "{}"),
                "id": entry.get("id") or "",
            }
        )
    if role == "tool":
        source = str(item.get("tool_call_id") or "tool")
    return role, source, blocks


def _normalized_tools(tools: Any) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for tool in tools if isinstance(tools, list) else []:
        if not isinstance(tool, dict):
            continue
        if isinstance(tool.get("function"), dict):
            fn = tool["function"]
            result.append(
                {
                    "name": fn.get("name"),
                    "description": fn.get("description"),
                    "parameters": fn.get("parameters") or {},
                }
            )
        else:
            result.append(
                {
                    "name": tool.get("name"),
                    "description": tool.get("description"),
                    "parameters": tool.get("parameters") or tool.get("input_schema") or {},
                }
            )
    return result


def _output_segments(info: dict[str, Any]) -> list[dict[str, Any]]:
    labels = {"call": "工具调用", "reasoning": "思考", "text": "模型文本"}
    segments: list[dict[str, Any]] = []
    for kind, blocks in _block_groups(info.get("blocks") or []):
        segments.append(
            {
                "key": f"output:{len(segments)}",
                "label": labels[kind],
                "role": "assistant",
                "outputKind": kind,
                "output": True,
                "tokens": max(1, _estimate(blocks)),
                "content": list(blocks),
            }
        )
    return segments


def _next_request_ms(reader: calltrace.Reader, n: int) -> int | None:
    later = []
    for key in sorted(reader.requests):
        if key <= n:
            continue
        ts_ms = _ms(reader.requests[key].get("ts"))
        if ts_ms:
            later.append(ts_ms)
    return min(later) if later else None


def _orphan_end_ms(
    reader: calltrace.Reader, n: int, start_ms: int, turn: dict[str, Any] | None
) -> int:
    next_ms = _next_request_ms(reader, n)
    if next_ms:
        return max(start_ms, next_ms)
    if turn is not None:
        if turn.get("end_ms") is not None:
            return max(start_ms, int(turn["end_ms"]))
        last_ms = turn.get("last_ts_ms")
        if isinstance(last_ms, (int, float)):
            return max(start_ms, int(last_ms))
    return start_ms


def _turn_for(ts_ms: int, turns: list[dict[str, Any]], ordered_starts=None) -> dict[str, Any] | None:
    if not turns:
        return None
    if ordered_starts is not None:
        return turns[max(0, bisect_right(ordered_starts, ts_ms) - 1)]
    active = [
        turn
        for turn in turns
        if turn["start_ms"] <= ts_ms and (turn["end_ms"] is None or ts_ms <= turn["end_ms"])
    ]
    if active:
        return active[-1]
    before = [turn for turn in turns if turn["start_ms"] <= ts_ms]
    if before:
        return before[-1]
    return turns[0]


def _json_object(value: Any) -> dict[str, Any] | None:
    if isinstance(value, dict):
        return value
    if not isinstance(value, str):
        return None
    try:
        parsed = json.loads(value)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _attach_channel_sends(
    messages: dict[str, Any], steps: dict[str, list[dict[str, Any]]]
) -> None:
    for line_id, line_steps in steps.items():
        for step in line_steps:
            for tool in step.get("tools") or []:
                if tool.get("name") != "message":
                    continue
                args = _json_object(tool.get("arguments"))
                if not isinstance(args, dict):
                    continue
                target = args.get("target")
                if not isinstance(target, str) or not target.startswith("channel:"):
                    continue
                result = _json_object(tool.get("result"))
                message_id = result.get("id") if isinstance(result, dict) else None
                if not isinstance(message_id, str) or not message_id or message_id in messages:
                    continue
                at = tool.get("end", tool.get("start"))
                if not isinstance(at, (int, float)):
                    at = step.get("start") or step.get("end") or 0
                step_id = str(step.get("id") or "")
                cut = step_id.rfind(":")
                turn_id = step_id[:cut] if cut >= 0 else step_id
                step_ref = step_id
                params = {
                    key: args[key]
                    for key in (
                        "source",
                        "target",
                        "description",
                        "timeout_s",
                        "message",
                        "attachment",
                        "expect",
                        "delivery",
                        "delay_s",
                    )
                    if key in args
                }
                raw_message = params.get("message")
                text = ""
                if isinstance(raw_message, dict) and isinstance(raw_message.get("text"), str):
                    text = raw_message["text"]
                if not text and raw_message is not None:
                    text = json.dumps(raw_message, ensure_ascii=False)
                messages[message_id] = {
                    "messageId": message_id,
                    "turnId": turn_id,
                    "sourceTurnId": turn_id,
                    "sourceStepId": step_ref,
                    "fromLineId": line_id,
                    "toLineId": target,
                    "role": "assistant",
                    "source": str(args.get("source") or f"agent:{line_id}"),
                    "parts": [{"type": "text", "text": text}] if text else [],
                    "params": params,
                    "createdAt": at,
                    "sentAt": at,
                    "contextId": line_id,
                    "taskId": "",
                    "replyTo": "",
                    "deliveredAt": None,
                    "readAt": None,
                }


def _attach_send_anchors(
    messages: dict[str, Any], steps: dict[str, list[dict[str, Any]]]
) -> None:
    received = {
        str(message.get("messageId")): message
        for message in messages.values()
        if isinstance(message, dict) and message.get("fromLineId") != message.get("toLineId")
    }
    for line_id, line_steps in steps.items():
        for step in line_steps:
            for tool in step.get("tools") or []:
                if tool.get("name") != "message":
                    continue
                args = _json_object(tool.get("arguments"))
                result = _json_object(tool.get("result"))
                if not isinstance(args, dict) or not isinstance(result, dict):
                    continue
                target = args.get("target")
                message_id = result.get("id")
                if not isinstance(target, str) or not target.startswith("agent:"):
                    continue
                if not isinstance(message_id, str):
                    continue
                message = received.get(message_id)
                if (
                    not message
                    or message.get("fromLineId") != line_id
                    or message.get("toLineId") != target[len("agent:"):]
                ):
                    continue
                cut = str(step.get("id") or "").rfind(":")
                message["sourceTurnId"] = step["id"][:cut] if cut >= 0 else step.get("id", "")
                message["sourceStepId"] = step.get("id") or ""
                message["sentAt"] = tool.get("end", tool.get("start"))


def _trace_sources(home: Path):
    for record in cfg.list_agent_records(home):
        agent_id = record["id"]
        state = cfg.state_dir(home, agent_id)
        yield agent_id, record, state, bool(record.get("archive_pending"))


def _trace_file_stamp(path: Path):
    try:
        st = path.stat()
    except FileNotFoundError:
        return None
    return st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def build_view(home: Path, *, line_cache: dict | None = None) -> dict[str, Any]:
    home = Path(home)
    generated_at = int(time.time() * 1000)
    sources = list(_trace_sources(home))
    line_ids = {source[0] for source in sources}
    line_created_at = {
        line_id: _ms(record.get("created_at"))
        for line_id, record, _, _ in sources
    }
    cards: dict[str, Any] = {}
    line_map: dict[str, Any] = {}
    turns_map: dict[str, Any] = {}
    messages_map: dict[str, Any] = {}
    steps_map: dict[str, list[dict[str, Any]]] = {}
    if line_cache is not None:
        for removed in line_cache.keys() - line_ids:
            del line_cache[removed]

    for line_id, record, state, archived in sources:
        agent_id = line_id
        kind = str(record.get("kind") or "")
        binding = (
            {"type": "channel", "channel": record["channel"], "account": record["account"],
             **({"pluginId": record["channel"]} if record["channel"] != "local" else {})}
            if kind == "chat" and record.get("channel") and record.get("account")
            else None
        )
        cards[line_id] = {
            "identity": {
                "name": cfg.agent_title(record),
                "brief": kind + (f" · {record.get('channel')}:{record.get('account')}" if binding else ""),
                "scope": kind,
            },
            "skills": [],
        }
        running = not archived and agent_running(home, agent_id)
        context_window = _context_window(home, state / "session")
        stamp = None
        if line_cache is not None:
            # 运行中步骤的结束位置随当前时间移动，不能直接复用。
            if not running and _ms(record.get("created_at")):
                stamp = (record, context_window, *(_trace_file_stamp(path) for path in (
                    state / "events.jsonl", state / "trace/requests.jsonl", state / "trace/blobs.jsonl")))
                cached = line_cache.get(line_id)
                if cached and cached[0] == stamp:
                    _, line_map[line_id], steps_map[line_id], line_turns, line_messages = cached
                    turns_map.update(line_turns)
                    messages_map.update(line_messages)
                    continue
            line_cache.pop(line_id, None)
        line_turns = {}
        line_messages = {}
        events = cfg.read_jsonl(state / "events.jsonl")
        turns = parse_turns(events, agent_id)
        trace_path = state / "trace"
        reader: calltrace.Reader | None = None
        if trace_path.exists():
            try:
                reader = calltrace.Reader(trace_path)
            except Exception:  # noqa: BLE001
                reader = None
                stamp = None
        if not turns and reader is not None and reader.requests:
            ordered = sorted(reader.requests)
            first_ms = _ms(reader.requests[ordered[0]].get("ts"))
            if not first_ms:
                first_ms = generated_at
                stamp = None
            last_ms = first_ms
            for n in ordered:
                records_for_n = reader.responses.get(n) or []
                if records_for_n:
                    last_ms = max(last_ms, _ms(records_for_n[-1].get("ts")))
            turns.append(
                {
                    "id": f"{agent_id}:trace",
                    "number": 0,
                    "start_ms": first_ms,
                    "end_ms": last_ms,
                    "raw_status": "done",
                    "summary": "",
                    "error": None,
                    "inputs": [],
                    "tool_ends": [],
                }
            )
        created_at = _ms(record.get("created_at")) or generated_at
        updated_at = created_at
        line_steps: list[dict[str, Any]] = []
        tool_outputs = _collect_tool_outputs(reader) if reader is not None else {}
        turn_last_ms: dict[str, int] = {}

        if reader is not None:
            used_events: dict[str, set[int]] = {}
            starts = [t["start_ms"] for t in turns]
            ordered_starts = starts if all(
                starts[i] <= starts[i + 1] and turns[i]["end_ms"] is not None
                and turns[i]["end_ms"] <= starts[i + 1] for i in range(len(starts) - 1)
            ) else None
            request_numbers = sorted(reader.requests)
            latest_request = request_numbers[-1] if request_numbers else None
            for step_key, attempts in _step_groups(reader).items():
                first_n, outcome_n = attempts[0], _step_attempt(reader, attempts)
                first_rec, outcome_rec = reader.requests[first_n], reader.requests[outcome_n]
                start_ms = _ms(first_rec.get("ts"))
                turn = _turn_for(start_ms, turns, ordered_starts)
                turn_id = turn["id"] if turn else f"{agent_id}:t0"
                turn_number = turn["number"] if turn else 0
                try:
                    body = reader.body(outcome_n)
                except Exception:  # noqa: BLE001
                    body = {}
                if not isinstance(body, dict):
                    body = {}
                response_rec = _response_record(reader, outcome_n)
                output = reader.output(outcome_n)
                info = response_info(output)
                if response_rec is not None:
                    end_ms = _ms(response_rec.get("ts")) or start_ms
                    status = "completed" if response_rec.get("ok") else "failed"
                    usage = _usage_to_viewer(response_rec.get("usage"))
                else:
                    turn_status = _turn_status(turn, running) if turn else ("running" if running else "failed")
                    if turn_status == "running" and attempts[-1] == latest_request:
                        status = "running"
                        end_ms = generated_at
                    else:
                        status = "failed"
                        end_ms = _orphan_end_ms(reader, outcome_n, start_ms, turn)
                    usage = None
                tools: list[dict[str, Any]] = []
                for call in info.get("calls") or []:
                    tool: dict[str, Any] = {
                        "name": call.get("name") or "",
                        "arguments": call.get("arguments") or "{}",
                        "start": start_ms,
                    }
                    if call.get("id"):
                        tool["callId"] = call["id"]
                    result = None
                    result_end = None
                    if call.get("id"):
                        matched = _result_for(tool_outputs, str(call["id"]), outcome_n)
                        if matched is not None:
                            result_n, value = matched
                            result = value
                            next_rec = reader.requests.get(result_n) or {}
                            result_end = _ms(next_rec.get("ts")) or end_ms
                    if result is None and turn is not None:
                        used = used_events.setdefault(turn_id, set())
                        for index, event in enumerate(turn.get("tool_ends") or []):
                            if index in used or event.get("tool") != tool["name"]:
                                continue
                            if event.get("ts_ms", 0) < start_ms:
                                continue
                            used.add(index)
                            result = event.get("result") or ""
                            result_end = event.get("ts_ms") or end_ms
                            break
                    if result is None:
                        for call_id, value in reader.step_results(step_key):
                            if call_id == str(call.get("id") or ""):
                                result = value
                                result_end = end_ms
                                break
                    if result is not None:
                        tool["result"] = result
                        tool["ok"] = not str(result).startswith(("Error:", "message: "))
                        tool["end"] = result_end or end_ms
                    tools.append(tool)
                step = {
                    "id": f"{turn_id}:call-{first_n}",
                    "lineId": line_id,
                    "turn": turn_number,
                    "step": step_key,
                    "visibleStep": first_rec.get("visible_step"),
                    "start": start_ms,
                    "end": end_ms,
                    "status": status,
                    "model": body.get("model") or outcome_rec.get("model") or "",
                    "text": info["text"],
                    "reasoning": info["reasoning"],
                    "tools": tools,
                }
                if context_window:
                    step["contextWindow"] = context_window
                if usage:
                    step["usage"] = usage
                line_steps.append(step)
                turn_last_ms[turn_id] = max(turn_last_ms.get(turn_id, 0), end_ms)
                updated_at = max(updated_at, end_ms)

        line_steps.sort(key=lambda step: (step["start"], step["step"]))
        steps_map[line_id] = line_steps
        line_map[line_id] = {
            "lineId": line_id,
            "kind": kind,
            "state": "archived" if archived else "active",
            "runtimeStatus": "running" if running else "idle",
            "cardId": line_id,
            "cardRevision": 1,
            "createdAt": created_at,
            "updatedAt": max(updated_at, created_at),
            **({"binding": binding} if binding else {}),
            **(
                {
                    "task": {
                        "status": "working" if running else "idle",
                        "artifactIds": [],
                        "requesterLineId": str(record.get("delegator") or record.get("created_by") or ""),
                        "acceptance": str(record.get("title") or ""),
                    }
                }
                if kind == "task"
                else {}
            ),
        }

        for turn in turns:
            status = _turn_status(turn, running)
            end_ms = turn["end_ms"]
            if end_ms is None and not running:
                status = "failed"
                end_ms = max(
                    int(turn.get("last_ts_ms") or turn["start_ms"]),
                    turn_last_ms.get(turn["id"], 0),
                )
            turn_obj: dict[str, Any] = {
                "turnId": turn["id"],
                "lineId": line_id,
                "trigger": _turn_trigger(turn["inputs"]),
                "status": status,
                "startedAt": turn["start_ms"],
            }
            if end_ms is not None:
                turn_obj["completedAt"] = end_ms
                updated_at = max(updated_at, end_ms)
            else:
                updated_at = max(updated_at, turn["start_ms"])
            if turn.get("error"):
                turn_obj["error"] = str(turn["error"])
            line_turns[turn["id"]] = turn_obj

            for index, item in enumerate(turn["inputs"]):
                if not isinstance(item, dict):
                    continue
                text = _delivery_text(item)
                if not text:
                    continue
                source = str(item.get("source") or "user")
                created_ms = _ms(item.get("created_at")) or turn["start_ms"]
                message_id = str(item.get("id") or f"{turn['id']}:in:{index}")
                params: dict[str, Any] = {
                    "source": source,
                    "target": f"agent:{line_id}",
                    "message": item.get("message"),
                    "delivery": item.get("delivery") or "queue",
                }
                if item.get("description") is not None:
                    params["description"] = item["description"]
                if item.get("timeout_s") is not None:
                    params["timeout_s"] = item["timeout_s"]
                if item.get("attachment") is not None:
                    params["attachment"] = item["attachment"]
                if item.get("expect") is not None:
                    params["expect"] = item["expect"]
                line_messages[message_id] = {
                    "messageId": message_id,
                    "turnId": turn["id"],
                    "fromLineId": line_id,
                    "toLineId": line_id,
                    "role": "user",
                    "source": source,
                    "parts": [{"type": "text", "text": text}],
                    "params": params,
                    "createdAt": created_ms,
                    "contextId": line_id,
                    "taskId": "",
                    "replyTo": "",
                    "deliveredAt": turn["start_ms"],
                    "readAt": turn["start_ms"],
                }

        line_map[line_id]["updatedAt"] = max(updated_at, line_map[line_id]["createdAt"])
        turns_map.update(line_turns)
        messages_map.update(line_messages)
        if line_cache is not None and stamp is not None:
            line_cache[line_id] = stamp, line_map[line_id], line_steps, line_turns, line_messages

    # 发送方可能刚被创建或归档。跨 Agent 连线只写入本次快照，不能污染缓存。
    for mid, message in messages_map.items():
        source = message["source"]
        if source.startswith("agent:"):
            candidate = source[len("agent:"):]
            if candidate in line_ids and message["createdAt"] >= line_created_at[candidate]:
                messages_map[mid] = {**message, "fromLineId": candidate}
    _attach_channel_sends(messages_map, steps_map)
    _attach_send_anchors(messages_map, steps_map)
    return {
        "home": str(home),
        "generatedAt": generated_at,
        "snapshot": {
            "state": {
                "lines": line_map,
                "cards": cards,
                "messages": messages_map,
                "turns": turns_map,
                "artifacts": {},
            },
            "summaries": {},
            "thoughts": {},
        },
        "steps": {"lines": steps_map, "errors": {}},
    }


def step_context(home: Path, line_id: str, step_id: str, context_window: int | None = None) -> dict[str, Any]:
    home = Path(home)
    try:
        if not line_id.startswith("merged:"):
            cfg.validate_agent_id(line_id)
    except ValueError as exc:
        raise ValueError(f"Invalid lineId: {exc}") from None
    cut = step_id.rfind(":")
    if cut < 0:
        raise ValueError("stepId must be turn:step")
    turn_part, step_part = step_id[:cut], step_id[cut + 1:]
    if not turn_part or not step_part.startswith("call-") or not step_part[5:].isdigit():
        raise ValueError("Invalid step")
    n = int(step_part[5:])
    source = next((item for item in _trace_sources(home) if item[0] == line_id), None)
    if source is None:
        raise ValueError("Line not found")
    _, record, state, archived = source
    session_root = state / "session"
    trace_path = state / "trace"
    if not (trace_path / "requests.jsonl").exists():
        raise ValueError("Step not found")
    reader = calltrace.Reader(trace_path)
    if n not in reader.requests:
        raise ValueError("Step not found")
    rec = reader.requests[n]
    step_key = rec["step"]
    attempts = _step_groups(reader)[step_key]
    first_n = attempts[0]
    outcome_n = _step_attempt(reader, attempts)
    input_rec = reader.requests[first_n]
    outcome_rec = reader.requests[outcome_n]
    try:
        body = reader.body(first_n)
    except Exception:  # noqa: BLE001
        raise ValueError("Step not found") from None
    response_rec = _response_record(reader, outcome_n)
    output = reader.output(outcome_n)
    info = response_info(output)
    start_ms = _ms(input_rec.get("ts"))
    turns = parse_turns(cfg.read_jsonl(state / "events.jsonl"), line_id)
    if response_rec is not None:
        status = "completed" if response_rec.get("ok") else "failed"
        at_ms = _ms(response_rec.get("ts")) or start_ms
    else:
        turn = _turn_for(start_ms, turns)
        running = not archived and agent_running(home, line_id)
        turn_status = _turn_status(turn, running) if turn else ("running" if running else "failed")
        status = "running" if turn_status == "running" and attempts[-1] == max(reader.requests) else "failed"
        at_ms = start_ms or int(time.time() * 1000)
    key = input_rec.get("key") or ("input" if isinstance(body.get("input"), list) else "messages")
    system, items, tools = _request_segments(body, key)
    anthropic = key != "input" and "system" in body
    segments: list[dict[str, Any]] = []
    if system:
        segments.append(
            {
                "key": "system",
                "label": "System",
                "role": "system",
                "source": "system",
                "tokens": _estimate(system),
                "content": [{"type": "text", "text": system}],
            }
        )
    normalized_tools = _normalized_tools(tools)
    if normalized_tools:
        value = json.dumps(normalized_tools, ensure_ascii=False, separators=(",", ":"))
        segments.append(
            {
                "key": "tools",
                "label": "Tools",
                "role": "tools",
                "source": "tools",
                "tokens": _estimate(value),
                "content": [{"type": "text", "text": value}],
            }
        )
    for index, item in enumerate(items):
        role, source, blocks = _item_blocks(item, anthropic)
        if not blocks:
            continue
        groups = _block_groups(blocks) if role == "assistant" else [("", blocks)]
        for group_index, (kind, group) in enumerate(groups):
            segment_key = f"message:{index}" if len(groups) == 1 else f"message:{index}:{group_index}"
            segment: dict[str, Any] = {
                "key": segment_key,
                "label": f"#{index + 1} · {role}",
                "role": role,
                "source": source,
                "tokens": max(1, _estimate(group)),
                "content": list(group),
            }
            if kind:
                segment["kind"] = kind
            segments.append(segment)
    tokens = sum(segment["tokens"] for segment in segments) or 1
    turn_segments = _turn_segments(reader, first_n, body, key, anthropic, turns, turn_part)
    output_segments = _output_segments(info)
    step_segments = _step_input_segments(reader, input_rec, anthropic)
    step_segments.extend(dict(segment) for segment in output_segments)
    step_segments.extend(_step_result_segments(reader, step_key))
    step_segments = _order_step_segments(step_segments)
    for note in reader.notes:
        if note.get("kind") == "step_status" and note.get("step") == step_key:
            text = note["text"]
            step_segments.append({"key": "step-status", "label": "步骤结束状态", "role": "developer",
                                  "source": "runtime", "tokens": _estimate(text),
                                  "content": [{"type": "text", "text": text}]})
    output_estimate = sum(segment["tokens"] for segment in output_segments)
    usage = _usage_to_viewer(response_rec.get("usage")) if response_rec is not None else None
    input_tokens = usage["inputTokens"] if usage else 0
    cache_read = usage["cacheReadTokens"] if usage else 0
    cache_write = usage["cacheWriteTokens"] if usage else 0
    output_tokens = usage["outputTokens"] if usage else 0
    used = (
        input_tokens + cache_read + cache_write + output_tokens
        if usage is not None
        else tokens + output_estimate
    )
    configured_window = context_window if context_window is not None else _context_window(home, session_root)
    window = configured_window if configured_window and configured_window > 0 else used
    model = body.get("model") or outcome_rec.get("model") or ""
    call: dict[str, Any] = {
        "id": f"{model or 'model'}@{at_ms}",
        "model": model,
        "at": at_ms,
        "status": status,
    }
    if usage is not None:
        call["usage"] = usage
    warnings = (
        []
        if configured_window and configured_window > 0
        else ["模型未配置上下文窗口（context_window），剩余空间按本次用量计算。"]
    )
    return {
        "generatedAt": int(time.time() * 1000),
        "context": {
            "window": window or 1,
            "inputTokens": input_tokens,
            "cacheReadTokens": cache_read,
            "cacheWriteTokens": cache_write,
            "outputTokens": output_tokens,
            "calls": [call],
            "segments": segments,
            "turnSegments": turn_segments,
            "stepSegments": step_segments,
            "outputSegments": output_segments,
            "tokens": tokens,
            "reserve": 0,
            "delta": {},
            "warnings": warnings,
        },
    }
