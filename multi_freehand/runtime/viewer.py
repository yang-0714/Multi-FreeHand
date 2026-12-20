"""Local Web assets, native pet integration and backend selection."""
from __future__ import annotations

import gzip
import json
import os
import re
import sys
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from . import credentials, instance_api, pet_window, plugin_registry, web_backend

WEB_DIR = Path(__file__).resolve().parents[1] / "web"
VIEWER_HTML = WEB_DIR / "viewer.html"
WEB_FILES = {
    "/pet.js": ("pet.js", "application/javascript; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
    "/workbench.css": ("workbench.css", "text/css; charset=utf-8"),
    "/panels.css": ("panels.css", "text/css; charset=utf-8"),
    "/viewer.css": ("viewer.css", "text/css; charset=utf-8"),
    "/md.js": ("md.js", "application/javascript; charset=utf-8"),
    "/backend.js": ("backend.js", "application/javascript; charset=utf-8"),
}


def start_viewer(home: Path, port: int = 8812, host: str = "127.0.0.1",
                 router: Any = None, instance: Any = None, *,
                 management_only: bool = False) -> ThreadingHTTPServer:
    home = Path(home)
    selection = None if management_only else web_backend.Selection(home)
    credentials.load_credentials(home)
    media = sorted((WEB_DIR / "pet-media").glob("*.webm"), key=lambda f: f.stem)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *values):
            sys.stderr.write("[viewer] " + (fmt % values) + "\n")

        def _send_bytes(self, status, body, content_type, cache="no-store"):
            compressed = len(body) >= 512 and "gzip" in (self.headers.get("accept-encoding") or "").lower()
            if compressed:
                body = gzip.compress(body, compresslevel=5)
            self.send_response(status)
            self.send_header("content-type", content_type)
            self.send_header("cache-control", cache)
            if hasattr(self, "target"):
                self.send_header("X-MFH-Target", self.target)
            if compressed:
                self.send_header("content-encoding", "gzip")
                self.send_header("vary", "accept-encoding")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_json(self, status, payload):
            if selection and hasattr(self, "target") and self.command == "GET":
                current = selection.snapshot()[0]
                if current != self.target:
                    self.target = current
                    status, payload = 409, {"error": "The selected instance has changed"}
            self._send_bytes(status, json.dumps(payload, ensure_ascii=False).encode(),
                             "application/json; charset=utf-8")

        def _handle(self, method):
            path = urllib.parse.urlsplit(self.path).path
            try:
                if method == "GET" and path in ("/", "/index.html", "/pet"):
                    html = (WEB_DIR / "pet.html" if path == "/pet" else VIEWER_HTML).read_bytes()
                    target, scope = "", ""
                    if selection:
                        with selection.lock:
                            target = selection.snapshot()[0]
                            scope = selection.scope
                    self._send_bytes(200, html.replace(b"__MFH_SCOPE__", scope.encode())
                                     .replace(b"__MFH_TARGET__", target.encode()), "text/html; charset=utf-8")
                    return
                if method == "GET" and path in WEB_FILES:
                    filename, content_type = WEB_FILES[path]
                    self._send_bytes(200, (WEB_DIR / filename).read_bytes(), content_type)
                    return
                if self.headers.get("X-MFH-Home") and urllib.parse.unquote(self.headers["X-MFH-Home"]) != str(home):
                    self._send_json(409, {"error": "Instance directory mismatch"})
                    return
                active = []
                if selection and path.startswith("/api/") and path != "/api/pet/actions":
                    admin = path == "/api/backends" or path.startswith("/api/backends/")
                    with selection.lock:
                        self.target, active = selection.snapshot()
                        supplied = self.headers.get("X-MFH-Target")
                        if active and self.headers.get("X-MFH-Home"):
                            self._send_json(409, {"error": "This endpoint selects another backend"})
                            return
                        local_host = urllib.parse.urlsplit("//" + self.headers.get("Host", "")).hostname in {
                            "localhost", "127.0.0.1", "::1"}
                        if (active or admin) and not local_host:
                            self._send_json(403, {"error": "Backend selection requires the local workbench"})
                            return
                        if ((supplied is not None and supplied != self.target) or
                                (not supplied and method != "GET" and (active or admin or selection.changed))):
                            self._send_json(409, {"error": "The selected instance has changed"})
                            return
                        if admin:
                            if path == "/api/backends" and method == "GET":
                                self._send_json(200, selection.inventory())
                                return
                            match = re.fullmatch(r"/api/backends/([\w-]+)/(enabled|config)", path)
                            if method != "PUT" or not match:
                                raise instance_api.RouteNotFound("Unknown backend operation")
                            name, action = match.groups()
                            plugin = plugin_registry.get_plugin(home, name)
                            if not plugin or plugin["kind"] != "backend":
                                raise ValueError("Unknown local backend")
                            value = instance_api.read_body(self).get(action)
                            if action == "enabled" and isinstance(value, bool):
                                result = plugin_registry.set_plugin_enabled(home, name, value)
                            elif action == "config" and isinstance(value, dict):
                                result = plugin_registry.set_plugin_config(home, name, value)
                            else:
                                raise ValueError("Invalid backend settings")
                            self.target = selection.snapshot()[0]
                            self._send_json(200, result)
                            return
                if method == "GET" and path == "/api/pet/actions":
                    result = [{"name": f.stem, "url": f"pet-media/{i}"} for i, f in enumerate(media)]
                elif method == "GET" and path.startswith("/pet-media/"):
                    key = path[len("/pet-media/"):]
                    index = int(key) if key.isdigit() else -1
                    if not 0 <= index < len(media):
                        raise instance_api.RouteNotFound("Unknown pet media")
                    self._send_bytes(200, media[index].read_bytes(), "video/webm", "private, max-age=86400")
                    return
                elif method == "POST" and path == "/api/pet/open":
                    body = instance_api.read_body(self)
                    result = pet_window.launch(home, self,
                        instance_api._identifier(body.get("account", instance_api.DEFAULT_LOCAL_ACCOUNT)),
                        instance_api._identifier(body["conversation"]) if body.get("conversation") else "",
                        body.get("draft") is True)
                elif method == "GET" and path == "/healthz":
                    result = {"ok": True, "home": str(home), "pid": os.getpid()}
                else:
                    body = instance_api.read_body(self) if method in ("POST", "PUT") else None
                    if active:
                        if len(active) != 1:
                            self._send_json(409, {"error": "Multiple backends enabled; disable all but one"})
                            return
                        if not re.fullmatch(r"/api/(?:[\w-]+/)*[\w-]+", path):
                            raise ValueError("Invalid instance API path")
                        try:
                            result = web_backend.forward(*active[0], method, self.path, body)
                        except Exception as exc:
                            self._send_json(502, {"error": str(exc)})
                            return
                    else:
                        if selection and re.fullmatch(r"/api/plugins/[^/]+/(enabled|config)", path):
                            name = urllib.parse.unquote(path.split("/")[3])
                            if (plugin_registry.get_plugin(home, name) or {}).get("kind") == "backend":
                                raise ValueError("Use the local backend controls")
                        if instance is not None and hasattr(instance, "request"):
                            result = instance.request(method, self.path, body)
                        else:
                            result = instance_api.request(home, method, self.path, body, router=router, instance=instance)
                    if method == "GET" and path == "/api/workbench":
                        result["nativePet"] = bool(pet_window.executable(home))
                        if active:
                            backends = selection.inventory()["plugins"]
                            ids = {p["id"] for p in backends}
                            result["plugins"] = backends + [p for p in result["plugins"]
                                if p["id"] not in ids and p["kind"] != "backend"]
                            result["backendLabel"] = active[0][1].get("box") or active[0][0]["id"]
                self._send_json(200, result)
            except instance_api.RouteNotFound as exc:
                self._send_json(404, {"error": str(exc)})
            except Exception as exc:
                self._send_json(400, {"error": str(exc)})

        def do_GET(self):
            self._handle("GET")

        def do_POST(self):
            self._handle("POST")

        def do_PUT(self):
            self._handle("PUT")

        def do_DELETE(self):
            self._handle("DELETE")

    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, name="multi-freehand-viewer", daemon=True).start()
    return server
