#!/usr/bin/env python3
"""boss verification-shot: 查看账号浏览器当前页面（含安全验证页）的截图与文本。

Usage: python3 agents/<chat-id>/scripts/boss_verification_shot.py '<JSON arguments>'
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

raise SystemExit(agent_script.run("boss", "verification-shot"))
