#!/usr/bin/env python3
"""Run bili in the current Bilibili Chat/channel account's credential sandbox."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sys
import time

_PLUGINS = Path(__file__).resolve().parents[2]
if str(_PLUGINS) not in sys.path:
    sys.path.insert(0, str(_PLUGINS))
from _shared import platform_compat as pc

REAL_CLI = "bili" if os.name == "nt" else "/usr/local/bin/bili"
ACCOUNT_RE = re.compile(r"^[a-zA-Z0-9_-]+$")


def _same_file(left: Path, right: Path | None) -> bool:
    if right is None:
        return False
    try:
        return left.resolve() == right.resolve()
    except OSError:
        return False


def _resolve_account(home: Path, environ: dict[str, str]) -> str | None:
    if environ.get("MULTI_FREEHAND_CHANNEL") == "bili":
        account = environ.get("MULTI_FREEHAND_ACCOUNT") or "default"
        if not ACCOUNT_RE.fullmatch(account):
            raise ValueError("Invalid Bilibili account identifier")
        return account
    address = environ.get("MULTI_FREEHAND_AGENT", "")
    if address.startswith("agent:"):
        agent_id = address.removeprefix("agent:")
        if ACCOUNT_RE.fullmatch(agent_id):
            record_path = home / "states" / agent_id / "record.json"
            if record_path.exists():
                record = json.loads(record_path.read_text(encoding="utf-8"))
                if isinstance(record, dict) and record.get("channel") == "bili":
                    account = record.get("account")
                    if not isinstance(account, str) or not ACCOUNT_RE.fullmatch(account):
                        raise ValueError("Invalid Bilibili account identifier")
                    return account
    return None


def _pick(data: dict[str, object], *names: str) -> str:
    lowered = {str(key).strip().lower(): value for key, value in data.items() if isinstance(key, str)}
    for name in names:
        value = lowered.get(name.lower())
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _credential_path(home: Path, account: str) -> Path:
    return home / "states" / "plugins" / "bili" / "accounts" / f"{account}.json"


def account_settings(home: Path, account: str) -> dict[str, object]:
    settings_path = home / "states" / "plugins" / "bili" / "config.json"
    try:
        config = json.loads(settings_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError("Bilibili account configuration is unreadable; refusing fallback") from exc
    accounts = config.get("accounts") if isinstance(config, dict) else None
    settings = accounts.get(account) if isinstance(accounts, dict) else None
    if not isinstance(settings, dict):
        raise ValueError("Bilibili account is not configured; refusing fallback")
    return settings


def _sandbox_credential(home: Path, account: str, settings: dict[str, object] | None = None) -> Path:
    if settings is None:
        settings = account_settings(home, account)
    source = _credential_path(home, account)
    try:
        data = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError("Bilibili account credential file is unreadable; refusing fallback") from exc
    if not isinstance(data, dict):
        raise ValueError("Bilibili account credential must be a JSON object; refusing fallback")
    sessdata = _pick(data, "sessdata")
    if not sessdata:
        raise ValueError("Bilibili account credential is missing SESSDATA; refusing fallback")
    payload = {
        "sessdata": sessdata,
        "bili_jct": _pick(data, "bili_jct", "biliJct", "csrf", "csrf_token"),
        "ac_time_value": _pick(data, "ac_time_value", "acTimeValue"),
        "buvid3": _pick(data, "buvid3"),
        "buvid4": _pick(data, "buvid4"),
        "dedeuserid": _pick(data, "dedeuserid", "DedeUserID", "dede_user_id", "user_id", "uid"),
        "saved_at": time.time(),
    }
    try:
        device = json.loads(source.with_suffix(".device.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        device = {}
    if isinstance(device, dict):
        for key in ("buvid3", "buvid4", "b_nut", "_uuid", "bili_ticket", "bili_ticket_expires"):
            value = device.get(key)
            if isinstance(value, (str, int)) and str(value).strip() and not payload.get(key):
                payload[key] = str(value).strip()
    sandbox_home = home / "states" / "plugins" / "bili" / "cli-home" / account
    credential_dir = sandbox_home / ".bilibili-cli"
    credential_dir.mkdir(parents=True, exist_ok=True)
    credential_file = credential_dir / "credential.json"
    temporary = credential_file.with_name("credential.json.tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.chmod(0o600)
    os.replace(temporary, credential_file)
    credential_file.chmod(0o600)
    return sandbox_home


def account_sandbox(environ: dict[str, str]) -> tuple[Path, str, dict[str, object], Path] | None:
    home_value = environ.get("MULTI_FREEHAND_HOME")
    if not home_value:
        return None
    home = Path(home_value).expanduser().resolve()
    account = _resolve_account(home, environ)
    if account is None:
        return None
    settings = account_settings(home, account)
    sandbox_home = _sandbox_credential(home, account, settings)
    return home, account, settings, sandbox_home


def python_command(settings: dict[str, object], environ: dict[str, str]) -> str:
    configured = settings.get("python")
    if isinstance(configured, str) and configured.strip():
        return configured.strip()
    candidate = Path(_real_command(environ, settings)[0])
    try:
        with candidate.open("r", encoding="utf-8", errors="replace") as handle:
            first = handle.readline(512).strip()
    except OSError:
        return sys.executable
    if first.startswith("#!") and "python" in first:
        command = first[2:].strip().split()
        if os.path.basename(command[0]) == "env" and len(command) > 1:
            return command[1]
        return command[0]
    return sys.executable


def _search_path(
    environ: dict[str, str],
    skip_dirs: set[Path],
    shim: Path | None,
    name: str,
) -> str | None:
    excluded = set(skip_dirs)
    excluded.add(Path(__file__).resolve().parent)
    if shim is not None:
        excluded.add(shim.resolve().parent)
    return pc.find_executable(name, environ, excluded)


def _python_sibling_bili(
    settings: dict[str, object] | None,
    skip_dirs: set[Path],
    shim: Path | None,
) -> str | None:
    raw = settings.get("python") if isinstance(settings, dict) else None
    if not isinstance(raw, str) or not raw.strip():
        return None
    interpreter = Path(raw.strip()).expanduser()
    if not interpreter.is_absolute() and os.sep not in raw and "/" not in raw:
        return None
    candidate = interpreter.parent / ("bili.exe" if os.name == "nt" else "bili")
    try:
        allowed = (
            candidate.is_file()
            and os.access(candidate, os.X_OK)
            and not _same_file(candidate, shim)
            and candidate.resolve().parent not in skip_dirs
        )
        return str(candidate.resolve()) if allowed else None
    except OSError:
        return None


def _real_command(environ: dict[str, str], settings: dict[str, object] | None) -> list[str]:
    home_value = environ.get("MULTI_FREEHAND_HOME")
    skip_dirs: set[Path] = set()
    if home_value:
        skip_dirs.add((Path(home_value).expanduser().resolve() / "bin").resolve())
    shim_raw = environ.get("MULTI_FREEHAND_CLI_SHIM")
    shim = Path(shim_raw).expanduser() if shim_raw else None
    if shim is not None:
        try:
            skip_dirs.add(shim.resolve().parent)
        except OSError:
            skip_dirs.add(shim.parent)
    configured = settings.get("cli") if isinstance(settings, dict) else None
    if isinstance(configured, list) and configured and all(isinstance(arg, str) and arg for arg in configured):
        first = configured[0]
        if os.sep in first or "/" in first:
            candidate = Path(first).expanduser()
            if not candidate.is_absolute():
                candidate = Path.cwd() / candidate
            try:
                allowed = (
                    candidate.exists()
                    and os.access(candidate, os.X_OK)
                    and not _same_file(candidate, shim)
                    and candidate.resolve().parent not in skip_dirs
                )
            except OSError:
                allowed = False
            if allowed:
                return [str(candidate.resolve()), *configured[1:]]
        else:
            found = _search_path(environ, skip_dirs, shim, first)
            if found:
                return [found, *configured[1:]]
    found = _search_path(environ, skip_dirs, shim, "bili")
    if found:
        return [found]
    sibling = _python_sibling_bili(settings, skip_dirs, shim)
    if sibling:
        return [sibling]
    if pc.WINDOWS and shim is not None:
        raise FileNotFoundError("Install bili outside the Multi-FreeHand bin directory")
    return [REAL_CLI]


def account_command(environ: dict[str, str]) -> tuple[list[str], dict[str, str]]:
    env = dict(environ)
    home_value = env.get("MULTI_FREEHAND_HOME")
    if not home_value:
        return _real_command(env, None), env
    home = Path(home_value).expanduser().resolve()
    account = _resolve_account(home, env)
    if account is None:
        return _real_command(env, None), env
    settings = account_settings(home, account)
    sandbox_home = _sandbox_credential(home, account, settings)
    command = _real_command(env, settings)
    env["HOME"] = str(sandbox_home)
    if os.name == "nt":
        env["USERPROFILE"] = str(sandbox_home)
    return command, env


def main() -> int:
    try:
        command, env = account_command(dict(os.environ))
    except (OSError, ValueError, TypeError, AttributeError):
        # Never include environment values or credential-bearing config in diagnostics.
        print("bili: cannot load the Bilibili channel account configuration; refusing fallback", file=sys.stderr)
        return 2
    command = pc.command_argv([*command, *sys.argv[1:]], env)
    os.execvpe(command[0], command, env)
    return 0


if __name__ == "__main__":
    if sys.argv[1:] == ["--dependency-environments"]:
        config = json.load(sys.stdin)
        env = dict(os.environ)
        targets = {key: [] for key in ("bili_cli", "qrcode", "bilibili_api")}
        for account in (config.get("accounts") or {"default": {}}).values():
            cli = _real_command(env, account)[0]
            if Path(cli).is_file():
                binary = {"command": cli, "python": python_command({"cli": [cli]}, env)}
            else:
                configured = account.get("python") if isinstance(account, dict) else None
                if isinstance(configured, str) and configured.strip():
                    interpreter = configured.strip()
                    name = "bili.exe" if os.name == "nt" else "bili"
                    binary = {"command": str(Path(interpreter).expanduser().parent / name),
                              "python": interpreter}
                else:
                    binary = {"command": "bili", "python": python_command({"cli": [cli]}, env)}
            sdk = {"python": python_command(account, env)}
            for key, target in (("bili_cli", binary), ("qrcode", sdk), ("bilibili_api", sdk)):
                if target not in targets[key]:
                    targets[key].append(target)
        print(json.dumps(targets))
        raise SystemExit(0)
    raise SystemExit(main())
