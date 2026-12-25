"""Display text shared by channel verification and Chat creation."""
from typing import Any

from . import plugin_settings


def single_line(value: Any) -> str:
    text = value.strip() if isinstance(value, str) else ""
    if not text or "\n" in text or "\r" in text:
        return ""
    return text


def channel_label(plugin: dict[str, Any]) -> str:
    schema = plugin_settings.schema(plugin)
    label = single_line(schema.get("title")) if isinstance(schema, dict) else ""
    if label:
        return label
    channel = plugin.get("channel")
    if not isinstance(channel, dict):
        return ""
    return single_line(channel.get("label"))
