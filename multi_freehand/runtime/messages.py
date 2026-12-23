"""Addresses, message validation, rendering, and expect matching."""

from __future__ import annotations

import json
import math
import re
from typing import Any

DELIVERIES = ("queue", "steer", "remind")
CHANNEL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


def parse_address(address: str) -> dict[str, Any]:
    if not isinstance(address, str) or not address.strip():
        raise ValueError("address must be a non-empty string")
    if address.startswith("agent:"):
        agent_id = address[len("agent:"):]
        if not agent_id or "/" in agent_id or ":" in agent_id:
            raise ValueError(f"invalid agent address: {address!r}")
        return {"kind": "agent", "id": agent_id, "address": address}
    if address.startswith("channel:"):
        rest = address[len("channel:"):]
        parts = rest.split(":", 2)
        if len(parts) < 2 or not parts[0] or not parts[1]:
            raise ValueError(
                f"invalid channel address: {address!r}; expected channel:<name>:<account>[:peer]"
            )
        channel, account = parts[0], parts[1]
        if not CHANNEL_NAME_RE.fullmatch(channel):
            raise ValueError(f"invalid channel name in address: {address!r}")
        peer = parts[2] if len(parts) == 3 and parts[2] else None
        return {"kind": "channel", "channel": channel, "account": account, "peer": peer, "address": address}
    if address.startswith("plugin:"):
        name = address[len("plugin:"):]
        if not CHANNEL_NAME_RE.fullmatch(name):
            raise ValueError(f"invalid plugin address: {address!r}")
        return {"kind": "plugin", "id": name, "address": address}
    raise ValueError(
        f"invalid address: {address!r}; expected agent:<id>, channel:<name>:<account>[:peer] or plugin:<name>"
    )


def channel_address(channel: str, account: str, peer: str | None = None) -> str:
    base = f"channel:{channel}:{account}"
    return f"{base}:{peer}" if peer else base


def validate_expect(expect: Any) -> None:
    if not isinstance(expect, dict):
        raise ValueError("expect must be a map (key-value object), not a JSON string or list")
    for key, value in expect.items():
        if not isinstance(key, str) or not key:
            raise ValueError("expect keys must be non-empty strings")
        if isinstance(value, (dict, list)):
            raise ValueError("expect must be a flat single-level map; values cannot be maps or lists")


def validate_envelope(envelope: Any) -> dict[str, Any]:
    if not isinstance(envelope, dict):
        raise ValueError("message envelope must be a map (key-value object)")
    source, target = envelope.get("source"), envelope.get("target")
    if not isinstance(source, str) or not source.strip():
        raise ValueError("source is required and must be an address string")
    if not isinstance(target, str) or not target.strip():
        raise ValueError("target is required and must be an address string")
    parse_address(source)
    parse_address(target)
    description = envelope.get("description")
    if not isinstance(description, str) or not description.strip():
        raise ValueError("description is required and must be a non-empty string")
    result: dict[str, Any] = {
        "source": source,
        "target": target,
        "description": description,
    }
    for field in ("message", "attachment", "expect"):
        value = envelope.get(field)
        if value is not None:
            if not isinstance(value, dict):
                raise ValueError(f"{field} must be a map (key-value object), not a JSON string or list")
            if field == "expect":
                validate_expect(value)
            result[field] = value
    delivery = envelope.get("delivery") or "queue"
    if delivery not in DELIVERIES:
        raise ValueError(f"delivery must be one of {', '.join(DELIVERIES)}")
    result["delivery"] = delivery
    delay = envelope.get("delay_s")
    if delay is not None:
        if (
            isinstance(delay, bool)
            or not isinstance(delay, (int, float))
            or not math.isfinite(float(delay))
            or float(delay) <= 0
        ):
            raise ValueError("delay_s must be a positive number of seconds")
        result["delay_s"] = float(delay)
    timeout = envelope.get("timeout_s")
    if timeout is not None:
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not math.isfinite(float(timeout))
            or float(timeout) <= 0
        ):
            raise ValueError("timeout_s must be a positive number of seconds")
        result["timeout_s"] = float(timeout)
    return result


def render_message_text(envelope: dict[str, Any]) -> str:
    source = envelope.get("source", "")
    target = envelope.get("target", "")
    lines = [f"[message] source: {source}", f"target: {target}"]
    message = envelope.get("message")
    if message is not None:
        lines += ["message:", json.dumps(message, ensure_ascii=False, indent=2)]
    else:
        lines.append("(no persistent message body)")
    return "\n".join(lines)


def render_attachment_text(source: str, attachment: dict[str, Any]) -> str:
    return (
        f"[attachment from {source} - visible only during this turn]\n"
        + json.dumps(attachment, ensure_ascii=False, indent=2)
    )


def message_matches_expect(expect: Any, message: Any) -> bool:
    """Whether a reply *message* map satisfies *expect*.

    An absent or empty expect accepts any reply. Otherwise expect is a flat single-level map: every
    expect key must exist in the reply message map with a non-empty value. String expect values
    describe the expected content; other values (such as booleans) must match exactly. Extra reply
    fields are allowed.
    """
    if expect is None:
        return True
    if not isinstance(expect, dict):
        return False
    if not expect:
        return True
    if not isinstance(message, dict):
        return False
    for key, required in expect.items():
        if key not in message:
            return False
        actual = message[key]
        if isinstance(required, str):
            if actual is None:
                return False
            if isinstance(actual, str):
                if not actual.strip():
                    return False
            elif isinstance(actual, (list, dict)) and not actual:
                return False
        elif type(actual) is not type(required) or actual != required:
            return False
    return True


def render_expect_text(source: str, expect: dict[str, Any]) -> str:
    return (
        f"[expect from {source} - reply to this source with the message tool before ending this turn]\n"
        "The reply message map must contain every expect field with a non-empty value. "
        "String expectation values describe the expected content; other values must match exactly.\n"
        + json.dumps(expect, ensure_ascii=False, indent=2)
    )


def render_turn_sections(envelope: dict[str, Any]) -> str:
    """Render the turn-scoped attachment and expect sections for one delivery."""
    source = envelope.get("source", "")
    parts: list[str] = []
    if envelope.get("attachment") is not None:
        parts.append(render_attachment_text(source, envelope["attachment"]))
    if envelope.get("expect") is not None:
        parts.append(render_expect_text(source, envelope["expect"]))
    return "\n\n".join(parts)


def render_delivery_text(envelope: dict[str, Any]) -> str:
    """Render one delivery as a single text block: persistent message followed by turn-scoped sections."""
    base = render_message_text(envelope)
    extra = render_turn_sections(envelope)
    return f"{base}\n\n{extra}" if extra else base


def strip_turn_sections(text: str) -> str:
    """Remove rendered attachment/expect sections, leaving the persistent message text."""
    markers = [text.find(marker) for marker in ("\n\n[attachment from ", "\n\n[expect from ")]
    cuts = [index for index in markers if index >= 0]
    return text[: min(cuts)] if cuts else text


def expect_reminder(pending: list[dict[str, Any]]) -> str:
    count = len(pending)
    noun = "message" if count == 1 else "messages"
    lines = [f"[harness] You still have {count} {noun} awaiting a reply."]
    for item in pending:
        source = str(item.get("source") or "unknown")
        description = " ".join(str(item.get("description") or "").split())
        if len(description) > 120:
            description = description[:117] + "..."
        fields = [str(field) for field in item.get("fields") or []]
        detail = f"- {source}"
        if description:
            detail += f" ({description})"
        if fields:
            detail += ": missing fields: " + ", ".join(fields)
        else:
            detail += ": reply via message tool"
        lines.append(detail)
    return "\n".join(lines)


def channel_send_notice(notice: dict[str, Any]) -> str:
    """Render a channel send failure/timeout notice as a turn-scoped harness note."""
    target = str(notice.get("target") or "")
    status = str(notice.get("status") or "failed")
    verb = "timed out" if notice.get("type") == "message_timeout" else "failed"
    details = [f"status={status}"]
    if notice.get("timeout") is not None:
        details.append(f"timeout={float(notice['timeout']):g}s")
    if notice.get("description"):
        details.append(f"description={notice['description']}")
    if notice.get("error"):
        details.append(f"error={notice['error']}")
    if notice.get("exit_code") is not None:
        details.append(f"exit_code={notice['exit_code']}")
    return f"[harness] Channel message to {target} {verb} ({'; '.join(details)})."
