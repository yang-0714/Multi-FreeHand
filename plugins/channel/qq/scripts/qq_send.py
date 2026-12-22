#!/usr/bin/env python3
"""qq send: 发送 QQ 消息（文本或富媒体）；sent=true/false/unknown，unknown 不自动重试。

Usage: python3 agents/<chat-id>/scripts/qq_send.py '<JSON arguments>'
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

raise SystemExit(agent_script.run("qq", "send"))
