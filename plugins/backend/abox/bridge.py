"""ABox 上的实例桥接服务；业务请求仍交给 runtime。"""
from __future__ import annotations

import json
import hashlib
import hmac
import os
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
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


def serve(root, port, key_hash):
    last_use = time.monotonic()
    active = 0
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = 60

        def log_message(self, *args):
            pass

        def reply(self, status, value):
            data = json.dumps(value, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            if self.close_connection:
                self.send_header("Connection", "close")
            self.send_header("X-MFH-Bridge-Version", "1")
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):
            nonlocal active, last_use
            try:
                size = int(self.headers.get("Content-Length", "-1"))
                if not 0 <= size <= 1024 * 1024 or self.headers.get("Transfer-Encoding"):
                    self.close_connection = True
                    return self.reply(400, {"error": "Invalid request length"})
                payload = json.loads(self.rfile.read(size))
            except (ValueError, OSError):
                self.close_connection = True
                return self.reply(400, {"error": "Invalid request"})
            supplied = payload.pop("sessionKey", None) if isinstance(payload, dict) else None
            if not isinstance(supplied, str) or not hmac.compare_digest(hashlib.sha256(supplied.encode()).hexdigest(), key_hash):
                self.close_connection = True
                return self.reply(403, {"error": "Wrong bridge session"})
            with lock:
                active += 1
            try:
                if self.path.endswith("/ready"):
                    return self.reply(200, {"ready": True})
                if (not self.path.endswith("/rpc") or payload["method"] not in ("GET", "POST", "PUT", "DELETE")
                        or not re.fullmatch(r"/api/(?:[\w-]+/)*[\w-]+", urlsplit(payload["path"]).path)):
                    return self.reply(400, {"error": "Invalid instance request"})
                result = request({**payload, "root": root, "port": port})
                self.reply(200, result)
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True
            except Exception as exc:
                self.reply(400, {"error": str(exc)})
            finally:
                with lock:
                    active -= 1
                    last_use = time.monotonic()

    with ThreadingHTTPServer(("127.0.0.1", int(os.environ["WSH_PORT"])), Handler) as server:
        server.timeout = 5
        while True:
            server.handle_request()
            with lock:
                if not active and time.monotonic() - last_use > 180:
                    break


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    if sys.argv[1:2] == ["--serve"]:
        serve(sys.argv[2], int(sys.argv[3]), sys.argv[4])
    else:
        print(json.dumps(request(json.loads(sys.stdin.readline())), ensure_ascii=False))
