"""飞书账号的独立 lark-cli 配置和凭证绑定。"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

from _shared.common import write_json
from _shared import platform_compat as fcntl


def _lark_cli_config_alias(config_dir: Path) -> Path:
    if os.name == "nt":
        # Windows does not need the Unix socket path alias; avoid privileged symlinks.
        return config_dir
    root = Path("/tmp") / f"mf-lark-{os.getuid()}"
    if root.is_symlink() or (root.exists() and not root.is_dir()):
        raise RuntimeError(f"Unexpected lark-cli config root: {root}")
    root.mkdir(mode=0o700, exist_ok=True)
    info = root.lstat()
    if info.st_uid != os.getuid():
        raise RuntimeError(f"Unexpected owner for lark-cli config root: {root}")
    if info.st_mode & 0o077:
        os.chmod(root, 0o700)
    alias = root / hashlib.sha256(str(config_dir).encode("utf-8")).hexdigest()[:12]
    target = str(config_dir)
    if alias.is_symlink():
        try:
            if os.readlink(alias) == target:
                return alias
        except OSError:
            pass
        alias.unlink(missing_ok=True)
    elif alias.exists():
        if alias.is_dir():
            shutil.rmtree(alias)
        else:
            alias.unlink()
    os.symlink(target, alias)
    return alias


def ensure_lark_cli_store(
    home: Path,
    account: str,
    command: list[str],
    cli_env: dict[str, Any],
    app_id: str,
    app_secret: str,
) -> tuple[Path, Path]:
    base = Path(home) / "plugins" / "external" / "lark" / "state" / "cli" / account
    config_dir = base / "config"
    home_dir = base / "home"
    marker = base / "bound.json"
    digest = hashlib.sha256(f"{app_id}\0{app_secret}".encode("utf-8")).hexdigest()
    lock_path = base.parent / f".{account}.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as lock_handle:
        fcntl.flock(lock_handle, fcntl.LOCK_EX)
        try:
            try:
                record = json.loads(marker.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                record = None
            if (
                isinstance(record, dict)
                and record.get("appId") == app_id
                and record.get("digest") == digest
                and (config_dir / "lark-channel" / "config.json").is_file()
            ):
                return _lark_cli_config_alias(config_dir), home_dir
            if base.exists():
                shutil.rmtree(base)
            config_dir.mkdir(parents=True, mode=0o700)
            home_dir.mkdir(parents=True, mode=0o700)
            alias_dir = _lark_cli_config_alias(config_dir)
            channel_config = base / "channel.json"
            descriptor = os.open(channel_config, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                    handle.write(json.dumps({
                        "accounts": {"app": {"id": app_id, "secret": app_secret, "brand": "feishu"}},
                    }))
            except Exception:
                channel_config.unlink(missing_ok=True)
                raise
            bind_env = {
                **os.environ,
                **{str(key): str(value) for key, value in cli_env.items()},
            }
            for key in (
                "MULTI_FREEHAND_AGENT",
                "MULTI_FREEHAND_CHANNEL",
                "MULTI_FREEHAND_ACCOUNT",
                "LARKSUITE_CLI_APP_ID",
                "LARKSUITE_CLI_APP_SECRET",
                "LARK_CHANNEL_CONFIG",
            ):
                bind_env.pop(key, None)
            bind_env.update({
                "HOME": str(home_dir),
                "LARKSUITE_CLI_CONFIG_DIR": str(alias_dir),
                "LARK_CHANNEL": "1",
                "LARK_CHANNEL_CONFIG": str(channel_config),
            })
            if os.name == "nt":
                bind_env["USERPROFILE"] = str(home_dir)
            try:
                proc = subprocess.run(
                    fcntl.command_argv([*command, "config", "bind", "--source", "lark-channel", "--identity", "bot-only"], bind_env),
                    env=bind_env,
                    capture_output=True,
                    text=True, encoding="utf-8",
                    timeout=30,
                )
            finally:
                channel_config.unlink(missing_ok=True)
            if proc.returncode != 0:
                lines = (proc.stderr or proc.stdout or "").strip().splitlines()
                detail = lines[-1][:200] if lines else f"exit {proc.returncode}"
                raise RuntimeError(f"lark-cli config bind failed: {detail}")
            write_json(marker, {"appId": app_id, "digest": digest})
            os.chmod(marker, 0o600)
            return alias_dir, home_dir
        finally:
            fcntl.flock(lock_handle, fcntl.LOCK_UN)
