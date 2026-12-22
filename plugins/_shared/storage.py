"""内置插件共享的存储接口。目录结构由插件决定。"""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from pathlib import Path


def exchange(state_dir: Path, op: str, data: dict):
    root = Path(state_dir)
    if op == "init":
        root.mkdir(parents=True, exist_ok=True)
        return
    if op.startswith("config."):
        path = root / "config.json"
    elif op.startswith("credential."):
        account = data["account"]
        if not re.fullmatch(r"[A-Za-z0-9_-]+", account):
            raise ValueError("Invalid channel account")
        path = root / "accounts" / f"{account}.json"
    else:
        raise ValueError(f"Unknown storage operation: {op}")
    action = op.split(".")[1]
    if action == "read":
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except ValueError as exc:
            raise ValueError(f"Invalid JSON in {path}") from exc
        if not isinstance(value, dict):
            raise ValueError(f"{path} must contain a JSON object")
        return value
    if action == "delete":
        path.unlink(missing_ok=True)
    elif action == "write":
        atomic_write(path, json.dumps(data["value"], ensure_ascii=False, indent=2) + "\n")
    else:
        raise ValueError(f"Unknown storage operation: {op}")


def atomic_write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


if __name__ == "__main__":
    payload = json.load(sys.stdin) if not sys.stdin.isatty() else {}
    state_dir = payload.get("pluginStateDir") if isinstance(payload, dict) else None
    if not state_dir:
        home = Path(os.environ.get("MULTI_FREEHAND_HOME") or (Path.cwd() / ".multi-freehand")).expanduser()
        plugin = payload.get("plugin") if isinstance(payload, dict) else None
        if not plugin:
            plugin = Path(payload.get("pluginDir") or ".").name
        state_dir = home / "states" / "plugins" / plugin
    exchange(Path(state_dir), "init", {})
