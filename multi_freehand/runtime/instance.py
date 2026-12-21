"""Local runtime client and lifecycle control, scoped to one home."""

from __future__ import annotations

import errno
from . import platform_compat as fcntl
import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from typing import Any

# 首次启动可能需要下载多个插件的依赖。
START_TIMEOUT = 30 * 60

class RuntimeController:
    def __init__(self, home: Path, port: int):
        self.home = home.resolve()
        self.port = port
        self.url = f"http://127.0.0.1:{port}"
        self._child: subprocess.Popen | None = None
        self._closing = False

    @contextmanager
    def _transition(self):
        self.home.mkdir(parents=True, exist_ok=True)
        with (self.home / ".web-runtime.lock").open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            yield

    def _request(self, path: str, payload: dict | None = None, timeout: float = 60, *, method: str | None = None) -> dict:
        request = urllib.request.Request(self.url + path,
            data=None if payload is None else json.dumps(payload).encode(),
            method=method,
            headers={"Content-Type": "application/json", "X-Runtime-Home": urllib.parse.quote(str(self.home))})
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            raise ValueError(f"runtime {path}: {exc.code}: {exc.read().decode(errors='replace')}") from None

    def _health(self) -> dict | None:
        try:
            result = self._request("/health", timeout=2)
        except TimeoutError:
            return None
        except urllib.error.URLError as exc:
            reason = exc.reason
            if isinstance(reason, (TimeoutError, ConnectionRefusedError)) or getattr(reason, "errno", None) == errno.ECONNREFUSED:
                return None
            raise
        if not isinstance(result, dict) or result.get("ok") is not True or result.get("home") != str(self.home):
            raise RuntimeError(f"{self.url} does not serve runtime home {self.home}")
        return result

    def status(self) -> str:
        return "running" if self._health() else "stopped"

    def start(self, *, detached: bool = False, env: dict[str, str] | None = None) -> str:
        with self._transition():
            if self._closing:
                raise RuntimeError("web is shutting down")
            if self._health():
                return "running"
            if self._child is not None:
                self._release_child()
            log = self.home / "runtime" / "runtime.log"
            log.parent.mkdir(parents=True, exist_ok=True)
            with os.fdopen(os.open(log, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600), "ab") as handle:
                proc = subprocess.Popen(
                    [sys.executable, "-m", "multi_freehand", "--home", str(self.home), "serve",
                     "--port", str(self.port), *([] if detached else ["--watch-web"])],
                    stdin=subprocess.DEVNULL if detached else subprocess.PIPE,
                    stdout=handle, stderr=handle, env=env, **fcntl.process_options(detached=detached),
                )
            self._child = proc
            try:
                deadline = time.monotonic() + START_TIMEOUT
                while time.monotonic() < deadline:
                    health = self._health()
                    if health:
                        if detached:
                            self._child = None
                            threading.Thread(target=proc.wait, daemon=True).start()
                        return "running"
                    if proc.poll() is not None:
                        break
                    time.sleep(0.05)
                raise RuntimeError(f"runtime did not become ready; see {log}")
            except BaseException:
                self._release_child()
                raise

    def _release_child(self) -> None:
        proc = self._child
        if proc is not None:
            if proc.stdin is not None:
                proc.stdin.close()
            elif proc.poll() is None:
                proc.terminate()
            proc.wait(timeout=60)
            self._child = None

    def close(self) -> None:
        with self._transition():
            self._closing = True
            self._release_child()

    def stop(self) -> str:
        with self._transition():
            if self._health():
                self._request("/stop", {})
                # runtime 最后释放实例锁，此时渠道 worker 也已退出。
                with (self.home / ".runtime.lock").open("a") as handle:
                    deadline = time.monotonic() + 30
                    while True:
                        try:
                            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                            break
                        except BlockingIOError:
                            if time.monotonic() >= deadline:
                                raise RuntimeError("runtime did not stop in time") from None
                            time.sleep(0.05)
            self._release_child()
            return "stopped"

    def _command(self, action: str, **params: Any) -> dict:
        try:
            return self._request("/command", {"action": action, **params})
        except urllib.error.URLError as exc:
            raise ValueError(f"runtime is not running ({exc.reason})") from None

    def create_chat(self, channel: str, account: str, requester: str | None = None, title: str | None = None) -> dict:
        return self._command("agent_create", kind="chat", channel=channel, account=account, actor=requester, title=title)["agent"]

    def receive_external(self, channel: str, account: str, **delivery: Any) -> dict:
        return self._command("channel_receive", channel=channel, account=account, **delivery)

    def delete_agent(self, agent_id: str) -> dict:
        return self._command("agent_delete", id=agent_id)

    def request_budget_poll(self) -> None:
        if self._health():
            self._command("budget_poll")

    def pet_status(self) -> dict:
        return self._command("pet_status")

    def request(self, method: str, path: str, body: dict | None = None) -> dict:
        """Use the live API, or the same core handlers while the runtime is stopped."""
        from . import instance_api

        if urllib.parse.urlsplit(path).path in ("/api/instance/start", "/api/instance/stop") or not self._health():
            return instance_api.request(self.home, method, path, body, router=self, instance=self)
        return self._request(path, body, method=method)
