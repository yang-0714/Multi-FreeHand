"""One-shot ABox transport endpoint; all business handlers live in core runtime."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from urllib.parse import urlsplit

import start


def request(payload):
    from multi_freehand.runtime import credentials

    root = Path(payload["root"]).resolve()
    method, path, body = (payload[key] for key in ("method", "path", "body"))
    route = urlsplit(path).path
    port = payload["port"]
    if method == "POST" and route == "/api/instance/start":
        start.launch(root, port=port)
        return {"available": True, "state": "running"}
    if method == "POST" and route == "/api/instance/stop":
        return {"available": True, "state": start.manage(root, stop=True, port=port)["runtimeState"]}
    start.load_secrets(root / "secrets.env")
    credentials.load_credentials(root / "home")
    return start.controller(root, port).request(method, path, body)


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    # One JSON line works with CLI stdin streaming even before the input pipe closes.
    print(json.dumps(request(json.loads(sys.stdin.readline())), ensure_ascii=False))
