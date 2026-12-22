#!/usr/bin/env python3
"""Boss 插件初始化：准备 state 目录。"""
from __future__ import annotations

import json
import sys
from pathlib import Path


def main() -> int:
    try:
        payload = json.load(sys.stdin) if not sys.stdin.isatty() else {}
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    state_dir = payload.get("pluginStateDir")
    if state_dir:
        Path(state_dir).mkdir(parents=True, exist_ok=True)
    else:
        plugin_dir = Path(payload.get("pluginDir") or Path(__file__).resolve().parent)
        (plugin_dir / "state").mkdir(parents=True, exist_ok=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
