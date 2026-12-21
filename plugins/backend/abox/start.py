#!/usr/bin/env python3
"""Explicit ABox runtime lifecycle. No Web server or automatic restart."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from urllib.parse import urlsplit

CORE_PORT = int(os.environ.get("MULTI_FREEHAND_ABOX_PORT", "4318"))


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
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value


def prepare(root: Path) -> None:
    from multi_freehand.runtime import config as cfg, plugins, plugin_registry

    home = root / "home"
    load_secrets(root / "secrets.env")
    if not (home / "plugins").exists():
        plugins.install_bundled(home)
    if not cfg.config_path(home).exists():
        cfg.write_json(cfg.config_path(home), {"workdir": str(home / "workspace"), "model_adapter": "abox"})
    plugin = plugin_registry.get_plugin(home, "abox")
    if plugin and not plugin["enabled"]:
        plugin_registry.set_plugin_enabled(home, "abox", True)


def controller(root: Path, port: int | None = None):
    from multi_freehand.runtime.instance import RuntimeController

    record = root / "launcher.json"
    info = json.loads(record.read_text()) if record.exists() else {}
    if info and info.get("home") != str(root / "home"):
        raise RuntimeError("launcher record belongs to another home")
    selected_port = port or urlsplit(info.get("runtime", "")).port or CORE_PORT
    return RuntimeController(root / "home", selected_port)


def launch(root: Path, *, port: int | None = None) -> dict:
    from multi_freehand.runtime import config as cfg

    root = root.expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    runtime = controller(root, port)
    existing = runtime.status() == "running"
    if not existing:
        prepare(root)
        # Scope ABox's quiet-login flags to this runtime and its child shells.
        runtime.start(detached=True, env={
            **os.environ, "ABOX_INIT": "1", "ABOX_NO_UPDATE_CHECK": "1",
        })
    health = runtime._health()
    info = {"pid": health["pid"], "home": str(runtime.home), "runtime": runtime.url,
            "runtimeState": "running"}
    if not existing:
        cfg.write_json(root / "launcher.json", info)
    return {"state": "already-running" if existing else "running", **info}


def manage(root: Path, *, stop: bool, port: int | None = None) -> dict:
    root = root.expanduser().resolve()
    runtime = controller(root, port)
    if stop:
        runtime.stop()
    health = runtime._health()
    state = "running" if health else "stopped"
    return {"state": state, "runtimeState": state, "home": str(runtime.home),
            "pid": health["pid"] if health else None}


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    action = args.pop(0) if args and args[0] in ("manager", "start", "status", "stop") else "start"
    if len(args) > 1:
        raise SystemExit("usage: start.py [start|status|stop] [instance-root]")
    root = Path(args[0] if args else ".multi-freehand-instance")
    repo = Path(__file__).resolve().parents[3]
    if (repo / "multi_freehand").is_dir():
        sys.path.insert(0, str(repo))
    if action == "manager":
        raise SystemExit("ABox no longer needs a Web manager; use start or connect from the local workbench.")
    result = launch(root) if action == "start" else manage(root, stop=action == "stop")
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
