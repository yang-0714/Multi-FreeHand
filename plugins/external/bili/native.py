#!/usr/bin/env python3
"""Native Bilibili helpers that require the bili CLI Python environment."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import sys
from typing import Any


def _qr(text: str) -> int:
    try:
        import qrcode
    except ImportError:
        print(
            "Python module qrcode is required for Bilibili QR login; "
            "set accounts.<account>.python to an interpreter with qrcode",
            file=sys.stderr,
        )
        return 1
    buffer = io.BytesIO()
    qrcode.make(text).save(buffer, format="PNG")
    sys.stdout.write("data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode())
    return 0


def _comment(payload: Any) -> int:
    if not isinstance(payload, dict):
        print("comment payload must be a JSON object", file=sys.stderr)
        return 2
    resource = payload.get("resource")
    text = payload.get("text")
    raw_type = payload.get("type", 1)
    if not isinstance(text, str) or not text.strip():
        print("text is required", file=sys.stderr)
        return 2
    if not isinstance(resource, str) or not resource:
        print("resource is required", file=sys.stderr)
        return 2
    if isinstance(raw_type, bool) or not isinstance(raw_type, (int, str)) or not str(raw_type).isdigit() or int(raw_type) <= 0:
        print("type must be a positive integer", file=sys.stderr)
        return 2
    type_id = int(raw_type)
    try:
        from bili_auth import credential
        from bilibili_api import comment
        from bilibili_api.exceptions import ArgsException, ResponseCodeException, StatementException
    except ImportError as exc:
        print(
            "Python module bilibili_api is required for Bilibili comment send; "
            f"set accounts.<account>.python to an interpreter with bilibili_api ({exc})",
            file=sys.stderr,
        )
        return 1
    if type_id == 1:
        if resource.startswith("BV"):
            from bilibili_api.utils.aid_bvid_transformer import bvid2aid

            oid = bvid2aid(resource)
        elif resource.startswith("av") and resource[2:].isdigit():
            oid = int(resource[2:])
        elif resource.isdigit() and int(resource) > 0:
            oid = int(resource)
        else:
            print("video must be a BVID, av ID, or aid", file=sys.stderr)
            return 2
    else:
        if not resource.isdigit() or int(resource) <= 0:
            print("resource must be a positive numeric ID for this comment type", file=sys.stderr)
            return 2
        oid = int(resource)
    try:
        comment_type = comment.CommentResourceType(type_id)
    except ValueError:
        class _RawResourceType:
            def __init__(self, value: int) -> None:
                self.value = value

        comment_type = _RawResourceType(type_id)
    root = payload.get("root")
    parent = payload.get("parent")

    async def send() -> Any:
        return await comment.send_comment(
            text=text,
            oid=oid,
            type_=comment_type,
            root=int(root) if root is not None else None,
            parent=int(parent) if parent is not None else None,
            credential=credential(),
        )

    try:
        result = asyncio.run(send())
    except (ResponseCodeException, ArgsException, StatementException) as exc:
        print(str(exc), file=sys.stderr)
        return 3
    except Exception as exc:  # noqa: BLE001
        print(f"{exc.__class__.__name__}: {exc}", file=sys.stderr)
        return 1
    data = dict(result) if isinstance(result, dict) else {}
    rpid = data.get("rpid") or data.get("rpid_str")
    if rpid is None and isinstance(data.get("reply"), dict):
        rpid = data["reply"].get("rpid")
    if rpid is not None:
        data["messageId"] = str(rpid)
    print(json.dumps(data, ensure_ascii=False))
    return 0


def main() -> int:
    argv = sys.argv[1:]
    try:
        if argv[:1] == ["qr"] and len(argv) >= 2:
            return _qr(argv[1])
        if argv == ["comment"]:
            try:
                payload = json.load(sys.stdin)
            except (json.JSONDecodeError, OSError):
                print("comment expects a JSON object on stdin", file=sys.stderr)
                return 2
            return _comment(payload)
    except Exception as exc:  # noqa: BLE001
        print(str(exc), file=sys.stderr)
        return 1
    print("usage: native.py qr <text> | native.py comment < payload.json", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
