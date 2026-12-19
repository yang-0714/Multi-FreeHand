"""本地模型凭证的读写和加载。"""
from __future__ import annotations

import json
import os
import re
import uuid
from pathlib import Path
from typing import Any

from . import config as cfg

ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _credential_key_env(settings: dict[str, Any]) -> str:
    value = settings.get("api_key_env") or "OPENAI_API_KEY"
    if not isinstance(value, str) or not ENV_NAME_RE.fullmatch(value):
        raise ValueError(f"Invalid credential environment variable: {value}")
    return value


def _credentials_path(home: Path) -> Path:
    return Path(home) / "runtime" / "credentials.json"


def _read_credentials(home: Path) -> dict[str, str]:
    path = _credentials_path(home)
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8") or "{}")
    except json.JSONDecodeError as exc:
        raise ValueError("Invalid credentials file") from exc
    if not isinstance(data, dict):
        raise ValueError("Invalid credentials file")
    return {str(k): v for k, v in data.items() if isinstance(v, str)}


def load_credentials(home: Path) -> None:
    name = _credential_key_env(cfg.read_config(home))
    value = _read_credentials(home).get(name)
    if value:
        os.environ[name] = value


def model_credential_status(home: Path) -> dict[str, Any]:
    settings = cfg.read_config(home)
    key_env = _credential_key_env(settings)
    saved = _read_credentials(home)
    return {"keyEnv": key_env, "configured": bool(os.environ.get(key_env) or saved.get(key_env))}


def set_model_credential(home: Path, value: str) -> dict[str, Any]:
    secret = value.strip()
    if not secret:
        raise ValueError("Model credential is required")
    key_env = _credential_key_env(cfg.read_config(home))
    path = _credentials_path(home)
    with cfg.lock_for(path):
        saved = _read_credentials(home)
        saved[key_env] = secret
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
        temporary.write_text(json.dumps(saved, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
        os.chmod(path, 0o600)
    os.environ[key_env] = secret
    return {"keyEnv": key_env, "configured": True}
