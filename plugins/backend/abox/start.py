#!/usr/bin/env python3
"""Detached, explicitly started ABox Multi-FreeHand instance. No watchdog or automatic restart."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

CORE_PORT = int(os.environ.get("MULTI_FREEHAND_ABOX_PORT", "4318"))
WEB_PORT = int(os.environ.get("MULTI_FREEHAND_ABOX_WEB_PORT", "8812"))


def load_secrets(path: Path) -> None:
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value


def ensure_abox_config(home: Path) -> None:
    from multi_freehand.runtime import config as cfg

    path = cfg.config_path(home)
    settings = cfg.read_json(path, {})
    if not isinstance(settings, dict):
        settings = {}
    settings.setdefault("workdir", str(home / "workspace"))
    if not isinstance(settings.get("model_adapter"), str) or not settings["model_adapter"].strip():
        settings["model_adapter"] = "abox"
    visualization = settings.get("visualization")
    if not isinstance(visualization, dict):
        visualization = {}
    visualization["port"] = WEB_PORT
    settings["visualization"] = visualization
    cfg.write_json(path, settings)


def ensure_abox_plugin_enabled(home: Path) -> None:
    from multi_freehand.runtime import plugin_registry

    plugin = plugin_registry.get_plugin(home, "abox")
    if plugin is not None and not plugin.get("enabled", True):
        plugin_registry.set_plugin_enabled(home, "abox", True)


def fetch(url: str, timeout: float = 2.0) -> dict:
    with urllib.request.urlopen(url, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8") or "{}")


def web_health(home: Path, port: int = WEB_PORT) -> dict | None:
    try:
        viewer = fetch(f"http://127.0.0.1:{port}/healthz")
    except urllib.error.URLError as exc:
        if not isinstance(exc.reason, ConnectionRefusedError):
            raise
        return None
    if viewer.get("home") != str(home):
        raise RuntimeError(f"web port {port} is occupied by another instance")
    return viewer


def launch_info(pid: int, home: Path, runtime_state: str) -> dict:
    agents_dir = home / "states"
    agents = sum(1 for child in agents_dir.iterdir() if child.is_dir()) if agents_dir.exists() else 0
    return {
        "pid": pid,
        "home": str(home),
        "agents": agents,
        "runtime": f"http://127.0.0.1:{CORE_PORT}",
        "visualization": f"http://127.0.0.1:{WEB_PORT}",
        "runtimeState": runtime_state,
    }


def request_runtime_start() -> str:
    from multi_freehand.runtime.instance import START_TIMEOUT
    request = urllib.request.Request(
        f"http://127.0.0.1:{WEB_PORT}/api/instance/start",
        data=b"{}",
        headers={"content-type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=START_TIMEOUT + 15) as response:
        return json.load(response)["state"]


def launch(root: Path, *, start_runtime: bool = True) -> dict:
    root = root.expanduser().resolve()
    home = root / "home"
    root.mkdir(parents=True, exist_ok=True)
    state_file = root / "launcher.json"
    repo = Path(__file__).resolve().parents[3]
    if (repo / "multi_freehand").is_dir():
        sys.path.insert(0, str(repo))
    existing = web_health(home)
    def runtime_state():
        if start_runtime:
            return request_runtime_start()
        from multi_freehand.runtime.instance import RuntimeController
        return RuntimeController(home, CORE_PORT).status()

    if existing:
        return {"state": "already-running", **launch_info(existing["pid"], home, runtime_state())}
    load_secrets(root / "secrets.env")
    if not (home / "plugins").exists():
        from multi_freehand.runtime.plugins import install_bundled

        install_bundled(home)
    if not (home / "config.json").exists():
        ensure_abox_config(home)
    ensure_abox_plugin_enabled(home)
    env = dict(os.environ)
    if (repo / "multi_freehand").is_dir():
        env["PYTHONPATH"] = str(repo) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    log_path = root / "web.log"
    log = os.fdopen(
        os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600),
        "ab",
    )
    try:
        child = subprocess.Popen(
            [sys.executable, "-m", "multi_freehand", "--home", str(home), "web",
             "--management-only", "--runtime-port", str(CORE_PORT), "--port", str(WEB_PORT)],
            cwd=str(root),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            start_new_session=True,
        )
    finally:
        log.close()
    try:
        deadline = time.monotonic() + 120
        while child.poll() is None and time.monotonic() < deadline:
            web = web_health(home)
            if web and web["pid"] == child.pid:
                info = launch_info(child.pid, home, runtime_state())
                state_file.write_text(json.dumps(info) + "\n", encoding="utf-8")
                return {"state": "running", **info}
            time.sleep(0.1)
        raise RuntimeError(f"Web startup failed; inspect {log_path}")
    except BaseException:
        if child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
        raise


def manage(root: Path, *, stop: bool) -> dict:
    from multi_freehand.runtime.instance import RuntimeController

    root = root.expanduser().resolve()
    home = root / "home"
    record = root / "launcher.json"
    info = json.loads(record.read_text()) if record.exists() else {}
    if info and info.get("home") != str(home):
        raise RuntimeError("launcher record belongs to another home")
    web_port = urlsplit(info.get("visualization", "")).port or WEB_PORT
    core_port = urlsplit(info.get("runtime", "")).port or CORE_PORT
    web = web_health(home, web_port)
    controller = RuntimeController(home, core_port)
    runtime = controller.status()
    if stop:
        if web and (not web.get("pid") or web["pid"] != info.get("pid")):
            raise RuntimeError("live web PID does not match the launcher record")
        if runtime == "running":
            controller.stop()
        if web:
            os.kill(web["pid"], signal.SIGTERM)
            deadline = time.monotonic() + 60
            while True:
                try:
                    os.kill(web["pid"], 0)
                except ProcessLookupError:
                    break
                if time.monotonic() >= deadline:
                    raise RuntimeError("web did not stop")
                time.sleep(0.1)
        record.unlink(missing_ok=True)
        return {"state": "stopped", "runtimeState": controller.status(), "home": str(home)}
    return {"state": "running" if web else "stopped", "runtimeState": runtime,
            "home": str(home), "pid": web.get("pid") if web else None}


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    action = args.pop(0) if args and args[0] in ("manager", "start", "status", "stop") else "start"
    if len(args) > 1:
        raise SystemExit("usage: start.py [manager|start|status|stop] [instance-root]")
    root = Path(args[0] if args else ".multi-freehand-instance")
    repo = Path(__file__).resolve().parents[3]
    if (repo / "multi_freehand").is_dir():
        sys.path.insert(0, str(repo))
    try:
        result = launch(root, start_runtime=action == "start") if action in ("start", "manager") else manage(root, stop=action == "stop")
    except SystemExit as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
