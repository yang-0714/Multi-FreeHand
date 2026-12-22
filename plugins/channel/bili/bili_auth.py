"""Credential helper for bilibili_api scripts launched through bili-python."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any


def _device_values(path: Path, data: dict[str, Any]) -> dict[str, str]:
    values: dict[str, str] = {}
    try:
        import device as device_mod
    except ImportError:
        device_mod = None
    if device_mod is not None:
        device_path = os.environ.get("BILI_DEVICE_FILE")
        if device_path:
            values.update(device_mod.load(Path(device_path)))
        else:
            values.update(device_mod.load(path.with_name(f"{path.stem}.device.json")))
    for key in ("buvid3", "buvid4", "b_nut", "_uuid", "bili_ticket"):
        value = data.get(key)
        if isinstance(value, str) and value.strip() and not values.get(key):
            values[key] = value.strip()
    return values


def credential() -> Any:
    """Return a bilibili_api Credential for the current Bilibili chat account."""
    from bilibili_api.utils.network import Credential

    path = Path(
        os.environ.get("BILI_CREDENTIAL_FILE")
        or (Path.home() / ".bilibili-cli" / "credential.json")
    )
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError:
        raise RuntimeError(
            "Bilibili credential sandbox is unavailable; run this script with bili-python inside a Bilibili chat"
        ) from None
    except json.JSONDecodeError:
        raise RuntimeError("Bilibili credential sandbox is invalid") from None
    if not isinstance(data, dict) or not isinstance(data.get("sessdata"), str) or not data["sessdata"].strip():
        raise RuntimeError("Bilibili credential sandbox is missing SESSDATA")
    device = _device_values(path, data)
    return Credential(
        sessdata=data["sessdata"].strip(),
        bili_jct=str(data.get("bili_jct") or ""),
        buvid3=device.get("buvid3") or str(data.get("buvid3") or ""),
        buvid4=device.get("buvid4") or str(data.get("buvid4") or ""),
        dedeuserid=str(data.get("dedeuserid") or ""),
        ac_time_value=str(data.get("ac_time_value") or ""),
        **{
            key: device[key]
            for key in ("b_nut", "_uuid", "bili_ticket")
            if device.get(key)
        },
    )
