#!/usr/bin/env python3
"""ABox model catalog: list models supported by the configured provider gateway."""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

MODEL_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/@+\-]{0,199}$")
API_MODES = {
    "openai-responses": "responses",
    "openai-chat": "chat_completions",
}


def _home(request: dict[str, Any]) -> Path:
    raw = request.get("home") or os.environ.get("MULTI_FREEHAND_HOME") or ""
    return Path(raw).expanduser().resolve() if raw else Path.cwd()


def _token(home: Path, key_env: str) -> str:
    value = os.environ.get(key_env)
    if value:
        return value
    try:
        data = json.loads((home / "runtime" / "credentials.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    if isinstance(data, dict) and isinstance(data.get(key_env), str):
        return data[key_env]
    return ""


def _supported(entry: Any, mode: str | None) -> dict[str, Any] | None:
    if isinstance(entry, str):
        model_id = entry
        api_modes: list[str] = []
    elif isinstance(entry, dict):
        model_id = entry.get("id")
        raw_modes = entry.get("api_modes")
        api_modes = [item for item in raw_modes if isinstance(item, str)] if isinstance(raw_modes, list) else []
    else:
        return None
    if not isinstance(model_id, str) or not MODEL_NAME.fullmatch(model_id):
        return None
    if mode is not None and api_modes and mode not in api_modes:
        return None
    return {"id": model_id, **({"api_modes": api_modes} if api_modes else {})}


def main() -> int:
    raw = sys.stdin.read().strip()
    request = json.loads(raw) if raw else {}
    if not isinstance(request, dict):
        raise SystemExit("ABox model catalog requires an object")
    home = _home(request)
    try:
        config = json.loads((home / "config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        print(json.dumps({"models": []}))
        return 0
    if not isinstance(config, dict):
        print(json.dumps({"models": []}))
        return 0
    provider = str(request.get("provider") or config.get("provider") or "openai-responses")
    api_base = str(request.get("api_base") or config.get("api_base") or "").rstrip("/")
    if not api_base:
        print(json.dumps({"models": []}))
        return 0
    key_env = str(request.get("api_key_env") or config.get("api_key_env") or "OPENAI_API_KEY")
    headers = {"Accept": "application/json", "User-Agent": "multi-freehand-abox-model-catalog"}
    token = _token(home, key_env)
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        request_obj = urllib.request.Request(api_base + "/models", headers=headers)
        with urllib.request.urlopen(request_obj, timeout=10) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (OSError, ValueError, urllib.error.URLError):
        print(json.dumps({"models": []}))
        return 0
    entries = payload.get("data") if isinstance(payload, dict) else payload
    if not isinstance(entries, list):
        entries = []
    mode = API_MODES.get(provider)
    models: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in entries:
        item = _supported(entry, mode)
        if item is not None and item["id"] not in seen:
            seen.add(item["id"])
            models.append(item)
    print(json.dumps({"models": models}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
