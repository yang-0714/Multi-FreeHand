"""Supervise one channel worker process per enabled channel account."""

from __future__ import annotations

import hashlib
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from . import channels, config as cfg, plugin_registry, plugin_settings

REPO_ROOT = Path(__file__).resolve().parents[2]


def read_channel_workers(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def clear_channel_workers(path: Path) -> None:
    """Terminate channel workers recorded in channels.json and reset the file."""
    path = Path(path)
    workers = read_channel_workers(path)
    for entry in workers.values():
        pid = entry.get("pid") if isinstance(entry, dict) else None
        if not isinstance(pid, int) or isinstance(pid, bool) or not _alive(pid):
            continue
        try:
            if os.getpgid(pid) == pid:
                os.killpg(pid, signal.SIGTERM)
            else:
                os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and _alive(pid):
            time.sleep(0.05)
        if not _alive(pid):
            continue
        try:
            if os.getpgid(pid) == pid:
                os.killpg(pid, signal.SIGKILL)
            else:
                os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    if not workers:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text("{}\n", encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def _channel_credential_state(
    home: Path,
    plugin_id: str,
    account: str,
    channel: dict[str, Any],
) -> tuple[bool, str]:
    try:
        credential = channels.read_channel_credential(home, plugin_id, account)
    except ValueError:
        return False, ""
    if not channels.credential_configured(channel, credential):
        return False, ""
    encoded = json.dumps(credential, sort_keys=True).encode()
    return True, hashlib.sha256(encoded).hexdigest()[:16]


def channel_worker_specs(home: Path) -> dict[str, dict[str, Any]]:
    home = Path(home)
    chat_records = cfg.list_agent_records(home)
    desired: dict[str, dict[str, Any]] = {}
    for plugin in plugin_registry.list_plugins(home):
        if plugin.get("kind") != "external" or not plugin.get("enabled", True):
            continue
        plugin_id = plugin["id"]
        try:
            config = plugin_settings.read(home, plugin)
        except ValueError:
            continue
        configured = config.get("accounts", {})
        if not isinstance(configured, dict):
            continue
        accounts = configured.copy()
        if plugin["boundAccounts"]:
            for record in chat_records:
                if record.get("kind") == "chat" and record.get("channel") == plugin_id:
                    accounts.setdefault(record.get("account"), {})
        base = {key: value for key, value in config.items() if key != "accounts"}
        channel = plugin.get("channel")
        for account, settings in accounts.items():
            if not isinstance(account, str) or not channels.ACCOUNT_RE.fullmatch(account) or not isinstance(settings, dict):
                continue
            credential_digest = ""
            if channel is not None:
                configured, credential_digest = _channel_credential_state(home, plugin_id, account, channel)
                if not configured:
                    continue
            name = f"{plugin_id}-{account}"
            spec = json.dumps(
                {
                    "plugin": plugin_id,
                    "account": account,
                    "settings": settings,
                    "base": base,
                    "credential": credential_digest,
                },
                sort_keys=True,
                ensure_ascii=False,
            )
            desired[name] = {"plugin_id": plugin_id, "account": account, "spec": spec}
    return desired


class ChannelWorkerSupervisor:
    """Keep channel worker subprocesses in sync with enabled plugin configs."""

    def __init__(self, home: Path, url: str) -> None:
        self.home = Path(home)
        self.url = url
        self.state_path = self.home / "runtime" / "channels.json"
        self.log_dir = self.state_path.parent / "channel-workers"
        self._channels: dict[str, dict[str, Any]] = {}
        self._managed: dict[str, dict[str, Any]] = {}
        self._restart_after: dict[str, float] = {}
        self._lock = threading.RLock()
        self._reconcile_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _save_locked(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self._channels, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self.state_path)

    def _start_worker(self, name: str, item: dict[str, Any]) -> None:
        plugin_id = item["plugin_id"]
        account = item["account"]
        self.log_dir.mkdir(parents=True, exist_ok=True)
        log_path = self.log_dir / f"{name}.log"
        env = dict(os.environ)
        env["MULTI_FREEHAND_HOME"] = str(self.home)
        env["MULTI_FREEHAND_URL"] = self.url
        env["PATH"] = str(self.home / "bin") + os.pathsep + env.get("PATH", "")
        if (REPO_ROOT / "multi_freehand").is_dir():
            existing = env.get("PYTHONPATH", "")
            env["PYTHONPATH"] = str(REPO_ROOT) + ((os.pathsep + existing) if existing else "")
        log = os.fdopen(
            os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600),
            "ab",
        )
        try:
            child = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "multi_freehand",
                    "plugin",
                    plugin_id,
                    "worker",
                    json.dumps({"account": account}, ensure_ascii=False),
                ],
                cwd=str(self.home),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
                start_new_session=True,
            )
        finally:
            log.close()
        with self._lock:
            self._managed[name] = {"proc": child, "spec": item["spec"]}
            self._channels[name] = {"pid": child.pid, "status": "started", "log": str(log_path)}
            self._save_locked()

        def watch(proc: subprocess.Popen[Any], key: str, child_pid: int) -> None:
            code = proc.wait()
            with self._lock:
                entry = self._managed.get(key)
                if entry and entry["proc"] is proc:
                    self._managed.pop(key, None)
                    self._restart_after[key] = time.monotonic() + 0.5
                current = self._channels.get(key)
                if current and current.get("pid") == child_pid:
                    self._channels[key] = {**current, "status": "exited", "code": code}
                    try:
                        self._save_locked()
                    except OSError:
                        pass

        threading.Thread(target=watch, args=(child, name, child.pid), daemon=True).start()

    def _stop_worker(self, name: str) -> None:
        with self._lock:
            entry = self._managed.pop(name, None)
            self._restart_after.pop(name, None)
        proc = entry["proc"] if entry else None
        if proc is not None and proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except OSError:
                try:
                    proc.terminate()
                except OSError:
                    pass
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    try:
                        proc.kill()
                    except OSError:
                        pass
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    pass
        with self._lock:
            current = self._channels.get(name)
            if current and (proc is None or current.get("pid") == proc.pid):
                self._channels.pop(name, None)
                try:
                    self._save_locked()
                except OSError:
                    pass

    def reconcile(self) -> None:
        with self._reconcile_lock:
            if self._stop.is_set():
                return
            self._reconcile_locked()

    def _reconcile_locked(self) -> None:
        desired = channel_worker_specs(self.home)
        now = time.monotonic()
        with self._lock:
            current = list(self._managed.items())
        for name, entry in current:
            want = desired.get(name)
            if want is None or want["spec"] != entry["spec"] or entry["proc"].poll() is not None:
                self._stop_worker(name)
        for name, item in desired.items():
            with self._lock:
                if name in self._managed or now < self._restart_after.get(name, 0.0):
                    continue
            try:
                self._start_worker(name, item)
                with self._lock:
                    self._restart_after.pop(name, None)
            except OSError as exc:
                with self._lock:
                    self._restart_after[name] = now + 1.0
                print(f"[channels] cannot start {name}: {exc}", file=sys.stderr, flush=True)
        with self._lock:
            stale = [name for name in self._channels if name not in desired and name not in self._managed]
            if stale:
                for name in stale:
                    self._channels.pop(name, None)
                try:
                    self._save_locked()
                except OSError:
                    pass

    def start(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        clear_channel_workers(self.state_path)
        self._stop.clear()
        self.reconcile()
        self._thread = threading.Thread(target=self._watch, daemon=True, name="channel-workers")
        self._thread.start()

    def _watch(self) -> None:
        while not self._stop.wait(0.5):
            try:
                self.reconcile()
            except Exception as exc:  # noqa: BLE001
                print(f"[channels] plugin sync failed: {exc}", file=sys.stderr, flush=True)

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2)
        self._thread = None
        with self._reconcile_lock:
            with self._lock:
                names = list(self._managed)
            for name in names:
                self._stop_worker(name)
        clear_channel_workers(self.state_path)
