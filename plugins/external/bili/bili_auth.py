"""Credential helper for bilibili_api scripts launched through bili-python."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any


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
    return Credential(
        sessdata=data["sessdata"].strip(),
        bili_jct=str(data.get("bili_jct") or ""),
        buvid3=str(data.get("buvid3") or ""),
        buvid4=str(data.get("buvid4") or ""),
        dedeuserid=str(data.get("dedeuserid") or ""),
        ac_time_value=str(data.get("ac_time_value") or ""),
    )
