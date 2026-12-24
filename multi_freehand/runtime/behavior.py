"""Step-scoped behavior expectations bridge.

The runtime does not implement any matching algorithm itself. Before a model step
it asks an agent-maintained local script for expected behavior text, injects that
text as a harness note, removes the note right after the call, and records the
step's outcome in the call trace. All behavior logic lives in the agent-maintained
script and data.

The script is local and deterministic: it must not call a model or the network.
"""
from __future__ import annotations

import json
import math
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

DEFAULTS: dict[str, Any] = {
    "enabled": False,
    "script": "agents/shared/behavior/behavior_features.py",
    "timeout_s": 5.0,
}


def settings(config: dict[str, Any] | None) -> dict[str, Any]:
    """Resolved behavior settings from a config mapping (boolean or mapping)."""
    data = config if isinstance(config, dict) else {}
    raw = data.get("behavior_features")
    result = dict(DEFAULTS)
    if isinstance(raw, bool):
        result["enabled"] = raw
    elif isinstance(raw, dict):
        result["enabled"] = bool(raw.get("enabled", False))
        value = raw.get("script")
        if isinstance(value, str) and value.strip():
            result["script"] = value.strip()
        timeout = raw.get("timeout_s")
        if (isinstance(timeout, (int, float)) and not isinstance(timeout, bool)
                and math.isfinite(float(timeout)) and float(timeout) > 0):
            result["timeout_s"] = float(timeout)
    return result


def path_for(home: Path, value: str) -> Path:
    path = Path(value).expanduser()
    return path if path.is_absolute() else Path(home) / path


def _run_script(home: Path, script: Path, timeout: float, command: str,
                payload: Any) -> dict[str, Any]:
    if not script.is_file():
        return {"ok": False, "error": f"script not found: {script}"}
    argv = [sys.executable, str(script)] if script.suffix == ".py" else [str(script)]
    argv.append(command)
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["MULTI_FREEHAND_HOME"] = str(home)
    try:
        proc = subprocess.run(
            argv,
            input=json.dumps(payload, ensure_ascii=False),
            text=True,
            encoding="utf-8",
            capture_output=True,
            cwd=str(home),
            timeout=timeout,
            env=env,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"timed out after {timeout:g}s"}
    except UnicodeError as exc:
        return {"ok": False, "error": f"script I/O encoding error: {exc}"}
    except OSError as exc:
        return {"ok": False, "error": str(exc)}
    if proc.returncode != 0:
        stderr = (proc.stderr or "").strip().replace("\n", " ")[:500]
        error = f"exit {proc.returncode}" + (f": {stderr}" if stderr else "")
        return {"ok": False, "error": error}
    raw = (proc.stdout or "").strip()
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        return {"ok": False, "error": f"invalid JSON stdout: {exc}"}
    return {"ok": True, "result": data}


def _parse_outputs(raw: Any) -> tuple[list[dict[str, str]] | None, str | None]:
    if not isinstance(raw, list):
        return None, "expect_behavior stdout must be a JSON array"
    outputs: list[dict[str, str]] = []
    for item in raw:
        if not isinstance(item, dict):
            return None, "expect_behavior output items must be objects with 'type' and 'description'"
        kind = item.get("type")
        description = item.get("description")
        if not isinstance(kind, str) or not kind.strip():
            return None, "expect_behavior output item 'type' must be a non-empty string"
        kind = kind.strip()
        if kind == "input":
            return None, "expect_behavior output 'type' cannot be 'input'"
        if not isinstance(description, str):
            return None, "expect_behavior output item 'description' must be a string"
        description = description.strip()
        if description:
            outputs.append({"type": kind, "description": description})
    return outputs, None


def expect_behavior(
    home: Path, config: dict[str, Any] | None, inputs: list[dict[str, str]],
) -> tuple[list[dict[str, str]] | None, str | None]:
    """Return (expected behavior items or None, error or None)."""
    opts = settings(config)
    if not opts["enabled"]:
        return None, None
    script = path_for(Path(home), opts["script"])
    run = _run_script(Path(home), script, float(opts["timeout_s"]), "expect_behavior", inputs)
    if not run.get("ok"):
        return None, str(run.get("error") or "expect_behavior failed")
    return _parse_outputs(run.get("result"))
