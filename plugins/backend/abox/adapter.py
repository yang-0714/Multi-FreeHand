#!/usr/bin/env python3
"""ABox ModelZoo request adapter: stable session affinity for implicit prompt caching."""

from __future__ import annotations

import hashlib
import json
import sys


def main() -> int:
    raw = sys.stdin.read()
    request = json.loads(raw)
    if not isinstance(request, dict) or not isinstance(request.get("session"), str) or not request["session"].strip():
        raise SystemExit("ABox model adapter requires a session")
    key = hashlib.sha256(request["session"].encode("utf-8")).hexdigest()
    body = request.get("body") if isinstance(request.get("body"), dict) else {}
    headers = request.get("headers") if isinstance(request.get("headers"), dict) else {}
    print(
        json.dumps(
            {
                "body": {**body, "prompt_cache_key": key},
                "headers": {
                    **headers,
                    "extra": json.dumps({"session_id": key}),
                    "x-client-request-id": key,
                    "x-session-affinity": key,
                    "session_id": key,
                },
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
