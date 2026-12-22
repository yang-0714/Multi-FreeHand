#!/usr/bin/env python3
"""Boss 插件初始化：准备 state 目录，并清理 agents/shared/boss 中已移除的旧 skill 文件。"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path


def main() -> int:
    try:
        payload = json.load(sys.stdin) if not sys.stdin.isatty() else {}
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    plugin_dir = Path(payload.get("pluginDir") or Path(__file__).resolve().parent)
    (plugin_dir / "state").mkdir(parents=True, exist_ok=True)
    home_text = os.environ.get("MULTI_FREEHAND_HOME")
    if not home_text:
        return 0
    home = Path(home_text)
    shared = home / "agents" / "shared" / (payload.get("plugin") or "boss")
    if not shared.is_dir():
        return 0
    source = plugin_dir / "skills"
    keep = ({path.relative_to(source) for path in source.rglob("*") if path.is_file()}
            if source.is_dir() else set())
    for path in sorted(shared.rglob("*"), key=lambda item: len(item.parts), reverse=True):
        if path.is_file() or path.is_symlink():
            if path.relative_to(shared) not in keep:
                path.unlink(missing_ok=True)
        elif path.is_dir():
            try:
                path.rmdir()
            except OSError:
                pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
