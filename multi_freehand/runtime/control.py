"""Router 控制接口，本地服务和 ABox 共用。"""
from __future__ import annotations

import json
import os
import sys
from urllib.parse import quote, unquote, urlsplit
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable

from .router import Router
from . import config, content_search, instance_api, memory


def dispatch(router: Router, body: dict[str, Any]) -> dict[str, Any]:
    action = body.get("action")
    if action == "status":
        return {"home": str(router.home), "url": router.url, "agents": router.status()}
    if action == "memory_store":
        content_search.store(router.home, body.get("text"))
        return {"inserted": 1}
    if action == "memory_search":
        return {"matches": content_search.search(router.home, body.get("query"))}
    if action == "memory_replace":
        return {"replaced": content_search.replace(router.home, body.get("old"), body.get("new"))}
    if action == "memory_patterns":
        return {"patterns": memory.service(router.home).graph.patterns(body.get("text"), memory.instance_settings(router.home))}
    if action == "memory_forget":
        return {"deleted": memory.service(router.home).graph.forget(body.get("id"))}
    if action in ("memory_add", "memory_query", "memory_cases"):
        settings = memory.instance_settings(router.home)
        if not settings["enabled"]:
            raise ValueError("behavior memory is disabled for this instance")
        if action == "memory_cases":
            return {"cases": memory.service(router.home).graph.cases(body.get("text"), settings)}
        fields = ("input", "tool_result", "output") if action == "memory_add" else ("input", "tool_result")
        for field in fields:
            if not isinstance(body.get(field), str) or not body[field].strip():
                raise ValueError(f"{field} must be nonempty text")
        graph = memory.service(router.home).graph
        if action == "memory_add":
            graph.insert([(body["input"], body["tool_result"], body["output"])], learned=True, cfg=settings)
            return {"inserted": 1}
        return {"paths": graph.query(body["input"], body["tool_result"], settings)}
    if action == "agent_list":
        return {"agents": router.records()}
    if action == "pet_status":
        return router.pet_status()
    if action == "agent_show":
        return {"agent": router.record(str(body.get("id") or ""))}
    if action == "agent_create":
        kind = body.get("kind")
        actor = body.get("actor")
        title = body.get("title")
        if kind == "task":
            if "id" in body:
                raise ValueError("Use task_id to set the Task identifier")
            return {
                "agent": router.create_task(
                    str(actor or ""),
                    title=title,
                    skill=body.get("skill"),
                    skill_file=body.get("skill_file"),
                    task_id=body.get("task_id"),
                )
            }
        if kind == "chat":
            channel = body.get("channel")
            account = body.get("account")
            if not channel or not account:
                raise ValueError("channel and account are required for a Chat agent")
            return {
                "agent": router.create_chat(
                    str(channel), str(account), requester=str(actor) if actor else None, title=title
                )
            }
        raise ValueError("agent kind must be task or chat")
    if action == "agent_delete":
        agent_id = body.get("id")
        if not isinstance(agent_id, str) or not agent_id:
            raise ValueError("id is required")
        return {"deleted": router.delete_agent(agent_id)}
    if action == "budget_poll":
        router.request_budget_poll()
        return {"ok": True}
    if action == "message_send":
        envelope = body.get("envelope")
        if not isinstance(envelope, dict):
            raise ValueError("envelope must be a map (key-value object)")
        return router.send(envelope)
    if action == "channel_take_ready":
        channel = body.get("channel")
        account = body.get("account")
        if not channel or not account:
            raise ValueError("channel and account are required")
        return {"job": router.channel_take_ready(str(channel), str(account))}
    if action == "channel_send_result":
        job_id = body.get("job_id")
        if not job_id:
            raise ValueError("job_id is required")
        return router.channel_send_result(
            str(job_id),
            str(body.get("status") or ""),
            message_id=body.get("message_id") if isinstance(body.get("message_id"), str) else None,
            error=body.get("error") if isinstance(body.get("error"), str) else None,
            exit_code=body.get("exit_code") if isinstance(body.get("exit_code"), int) and not isinstance(body.get("exit_code"), bool) else None,
        )
    if action == "channel_receive":
        channel = body.get("channel")
        account = body.get("account")
        if not channel or not account:
            raise ValueError("channel and account are required")
        return router.receive_external(
            str(channel),
            str(account),
            peer=body.get("peer"),
            text=body.get("text"),
            message=body.get("message"),
            attachment=body.get("attachment"),
            expect=body.get("expect"),
            delivery=body.get("delivery"),
            description=body.get("description"),
        )
    raise ValueError(f"unknown action: {action}")


def control_server(router: Router, host: str, port: int, log_name: str, *, stop: Callable[[], None] | None = None) -> ThreadingHTTPServer:
    class Lifecycle:
        def status(self):
            return "running"

        def start(self):
            return "running"

        def stop(self):
            # Run after the response has been sent.
            return "stopping"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *values: Any) -> None:
            sys.stderr.write(f"[{log_name}] " + (fmt % values) + "\n")

        def _send(self, status: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            if self.path.rstrip("/") == "/health":
                self._send(200, {"ok": True, "home": str(router.home), "url": router.url, "pid": os.getpid()})
            else:
                self._api("GET")

        def _api(self, method: str) -> None:
            path = urlsplit(self.path).path
            if self.headers.get("X-Runtime-Home") and unquote(self.headers["X-Runtime-Home"]) != str(router.home):
                self._send(409, {"error": "Instance directory mismatch"})
                return
            if path == "/api/instance/stop" and (
                    stop is None or self.client_address[0] != "127.0.0.1"
                    or self.headers.get("X-Runtime-Home") != quote(str(router.home))):
                self._send(403, {"error": "Instance stop requires the local controller"})
                return
            try:
                body = instance_api.read_body(self) if method in ("POST", "PUT") else None
                result = instance_api.request(router.home, method, self.path, body,
                                              router=router, instance=Lifecycle())
            except instance_api.RouteNotFound as exc:
                self._send(404, {"error": str(exc)})
                return
            except Exception as exc:
                self._send(400, {"error": str(exc)})
                return
            self._send(200, result)
            if method == "POST" and path == "/api/instance/stop":
                stop()

        def do_PUT(self) -> None:  # noqa: N802
            self._api("PUT")

        def do_DELETE(self) -> None:  # noqa: N802
            self._api("DELETE")

        def do_POST(self) -> None:  # noqa: N802
            if (self.path == "/stop" and stop is not None and self.client_address[0] == "127.0.0.1"
                    and self.headers.get("X-Runtime-Home") == quote(str(router.home))):
                self._send(200, {"stopping": True})
                stop()
                return
            if self.path.rstrip("/") != "/command":
                self._api("POST")
                return
            try:
                length = int(self.headers.get("content-length") or "0")
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
                result = dispatch(router, body)
            except Exception as exc:  # noqa: BLE001
                self._send(400, {"error": str(exc)})
                return
            self._send(200, result)

    return ThreadingHTTPServer((host, port), Handler)
