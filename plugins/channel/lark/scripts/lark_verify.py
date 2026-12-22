#!/usr/bin/env python3
"""lark verify: 测试飞书机器人凭证是否可用，返回机器人名称。

Usage: python3 agents/<chat-id>/scripts/lark_verify.py '<JSON arguments>'
Pass '-' to read the JSON arguments from stdin.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

plugins_root = os.environ.get("MULTI_FREEHAND_PLUGINS")
if not plugins_root:
    try:
        import multi_freehand
        plugins_root = str(Path(multi_freehand.__file__).resolve().parents[1] / "plugins")
    except Exception:
        raise SystemExit("error: cannot locate Multi-FreeHand plugins; set MULTI_FREEHAND_PLUGINS")
if plugins_root not in sys.path:
    sys.path.insert(0, plugins_root)
from _shared import agent_script  # noqa: E402

raise SystemExit(agent_script.run("lark", "verify"))
