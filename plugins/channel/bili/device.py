"""Persist a stable Bilibili web device identity for comment and SDK requests."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
)
DEVICE_KEYS = ("buvid3", "buvid4", "b_nut", "_uuid", "bili_ticket", "bili_ticket_expires")
SPI_URL = "https://api.bilibili.com/x/frontend/finger/spi"
TICKET_URL = "https://api.bilibili.com/bapis/bilibili.api.ticket.v1.Ticket/GenWebTicket"
TICKET_KEY = b"XgwSnGZ1p"
TICKET_TTL_S = 259200
TICKET_REFRESH_BEFORE_S = 86400


def load(path: Path | None) -> dict[str, str]:
    if path is None:
        return {}
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        key: str(data[key])
        for key in DEVICE_KEYS
        if isinstance(data.get(key), (str, int)) and str(data[key]).strip()
    }


def save(path: Path, device: dict[str, str]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(device, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.chmod(0o600)
    os.replace(temporary, path)
    path.chmod(0o600)


def make_uuid(now_ms: int) -> str:
    return f"{str(uuid.uuid4()).upper()}{now_ms % 100000:05d}infoc"


def ticket_sign(timestamp: int) -> str:
    return hmac.new(TICKET_KEY, f"ts{timestamp}".encode("utf-8"), hashlib.sha256).hexdigest()


def _request_json(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    form: dict[str, str] | None = None,
    timeout: float = 8.0,
) -> Any:
    body = urllib.parse.urlencode(form).encode("utf-8") if form else (b"" if method == "POST" else None)
    request = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8") or "{}")


def _cookie_header(credential: dict[str, Any], device: dict[str, str]) -> str:
    pairs: list[str] = []
    for key, value in (
        ("SESSDATA", credential.get("sessdata")),
        ("bili_jct", credential.get("bili_jct")),
        ("DedeUserID", credential.get("dedeuserid")),
        ("buvid3", device.get("buvid3") or credential.get("buvid3")),
        ("buvid4", device.get("buvid4") or credential.get("buvid4")),
        ("b_nut", device.get("b_nut")),
        ("_uuid", device.get("_uuid")),
        ("bili_ticket", device.get("bili_ticket")),
    ):
        if isinstance(value, str) and value:
            pairs.append(f"{key}={value}")
    return "; ".join(pairs)


def ensure(
    path: Path | None,
    credential: dict[str, Any],
    *,
    now_ms: int | None = None,
    fetch_ticket: bool = True,
    timeout: float = 8.0,
) -> dict[str, str]:
    """Best-effort fill and persist buvid, _uuid, b_nut and bili_ticket."""
    now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    device = load(path)
    changed = False
    headers = {"user-agent": UA, "referer": "https://www.bilibili.com"}

    for key in ("buvid3", "buvid4"):
        value = credential.get(key)
        if isinstance(value, str) and value.strip() and not device.get(key):
            device[key] = value.strip()
            changed = True
    if not device.get("buvid3") or not device.get("buvid4"):
        try:
            payload = _request_json(SPI_URL, headers=headers, timeout=timeout)
            data = payload.get("data") if isinstance(payload, dict) else None
            if isinstance(data, dict):
                if data.get("b_3"):
                    device["buvid3"] = str(data["b_3"])
                    changed = True
                if data.get("b_4"):
                    device["buvid4"] = str(data["b_4"])
                    changed = True
        except Exception:  # noqa: BLE001
            pass

    if not device.get("b_nut"):
        device["b_nut"] = str(now_ms // 1000)
        changed = True
    if not device.get("_uuid"):
        device["_uuid"] = make_uuid(now_ms)
        changed = True

    csrf = credential.get("bili_jct")
    if fetch_ticket and isinstance(csrf, str) and csrf.strip():
        try:
            expires = int(device.get("bili_ticket_expires") or 0)
        except (TypeError, ValueError):
            expires = 0
        if not device.get("bili_ticket") or expires * 1000 - now_ms < TICKET_REFRESH_BEFORE_S * 1000:
            try:
                timestamp = now_ms // 1000
                query = urllib.parse.urlencode({
                    "key_id": "ec02",
                    "hexsign": ticket_sign(timestamp),
                    "context[ts]": str(timestamp),
                    "csrf": csrf.strip(),
                })
                payload = _request_json(
                    f"{TICKET_URL}?{query}",
                    method="POST",
                    headers={
                        **headers,
                        "cookie": _cookie_header(credential, device),
                        "content-type": "application/x-www-form-urlencoded",
                    },
                    form={},
                    timeout=timeout,
                )
                data = payload.get("data") if isinstance(payload, dict) else None
                if isinstance(data, dict) and data.get("ticket"):
                    device["bili_ticket"] = str(data["ticket"])
                    created = int(data.get("created_at") or timestamp)
                    ttl = int(data.get("ttl") or TICKET_TTL_S)
                    device["bili_ticket_expires"] = str(created + ttl)
                    changed = True
            except Exception:  # noqa: BLE001
                pass

    if changed and path is not None:
        try:
            save(Path(path), device)
        except OSError:
            pass
    return device
