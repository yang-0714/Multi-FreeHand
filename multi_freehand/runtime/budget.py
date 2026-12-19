"""Router 和设置界面共用的唤醒预算配置。"""

from __future__ import annotations

import math
from typing import Any

NUMERIC_DEFAULTS = {
    "capYuan": 100.0,
    "refillYuanPerMinute": 1.0,
    "usdToCny": 7.0,
    "thresholdYuan": 80.0,
    "intervalSeconds": 300.0,
}


def settings(config: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(config, dict):
        raise ValueError("budget must be an object")
    result = {"enabled": config.get("enabled", True), "target": str(config.get("target") or "").strip()}
    if type(result["enabled"]) is not bool:
        raise ValueError("budget.enabled must be boolean")
    for key, default in NUMERIC_DEFAULTS.items():
        value = config.get(key, default)
        if type(value) not in (int, float) or not math.isfinite(value):
            raise ValueError(f"budget.{key} must be a finite number")
        if key in ("thresholdYuan", "refillYuanPerMinute"):
            if value < 0:
                raise ValueError(f"budget.{key} must not be negative")
        elif value <= 0:
            raise ValueError(f"budget.{key} must be positive")
        result[key] = float(value)
    return result
