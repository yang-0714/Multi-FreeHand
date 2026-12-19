#!/usr/bin/env python3
"""Run lark-cli in the current Lark Chat/channel account's configured environment."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sys

_PLUGINS = Path(__file__).resolve().parents[2]
if str(_PLUGINS) not in sys.path:
    sys.path.insert(0, str(_PLUGINS))
from external.lark.store import ensure_lark_cli_store  # noqa: E402

REAL_CLI = '/usr/local/bin/lark-cli'
ACCOUNT_RE = re.compile(r'^[a-zA-Z0-9_-]+$')


def _resolve_real_cli(environ: dict[str, str]) -> str:
    shim_raw = environ.get('MULTI_FREEHAND_CLI_SHIM')
    if not shim_raw:
        return REAL_CLI
    shim = Path(shim_raw).expanduser()
    real = Path(REAL_CLI)
    try:
        if real.exists() and real.resolve() != shim.resolve():
            return REAL_CLI
    except OSError:
        pass
    skip_dirs = set()
    home_value = environ.get('MULTI_FREEHAND_HOME')
    if home_value:
        skip_dirs.add((Path(home_value).expanduser().resolve() / 'bin').resolve())
    try:
        skip_dirs.add(shim.resolve().parent)
    except OSError:
        skip_dirs.add(shim.parent)
    self_path = Path(__file__).resolve()
    for entry in environ.get('PATH', '').split(os.pathsep):
        if not entry:
            continue
        directory = Path(entry).expanduser()
        try:
            resolved_dir = directory.resolve()
        except OSError:
            resolved_dir = directory
        if resolved_dir in skip_dirs:
            continue
        candidate = directory / 'lark-cli'
        try:
            if not candidate.exists() or not os.access(candidate, os.X_OK):
                continue
            resolved = candidate.resolve()
        except OSError:
            continue
        if resolved == self_path or resolved == shim.resolve():
            continue
        return str(candidate)
    return REAL_CLI


def _channel_credential(home: Path, account: str) -> dict[str, object]:
    path = home / "plugins" / "external" / "lark" / "state" / "accounts" / f'{account}.json'
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        raise ValueError('Lark account credential is not configured; refusing fallback') from None
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError('Lark account credential is unreadable; refusing fallback') from exc
    if not isinstance(data, dict):
        raise ValueError('Lark account credential must be a JSON object; refusing fallback')
    app_id = data.get('appId')
    app_secret = data.get('appSecret')
    if (
        not isinstance(app_id, str)
        or not app_id.strip()
        or not isinstance(app_secret, str)
        or not app_secret.strip()
    ):
        raise ValueError('Lark account credential is incomplete; refusing fallback')
    return {'appId': app_id.strip(), 'appSecret': app_secret.strip()}


def account_command(environ: dict[str, str]) -> tuple[list[str], dict[str, str]]:
    env = dict(environ)
    home_value = env.get('MULTI_FREEHAND_HOME')
    if not home_value:
        return [REAL_CLI], env
    home = Path(home_value).expanduser().resolve()
    account = None
    if env.get('MULTI_FREEHAND_CHANNEL') == 'lark':
        account = env.get('MULTI_FREEHAND_ACCOUNT') or 'default'
    else:
        address = env.get('MULTI_FREEHAND_AGENT', '')
        if address.startswith('agent:'):
            agent_id = address.removeprefix('agent:')
            if ACCOUNT_RE.fullmatch(agent_id):
                record_path = home / 'states' / agent_id / 'record.json'
                if record_path.exists():
                    record = json.loads(record_path.read_text())
                    if record.get('channel') == 'lark':
                        account = record.get('account')
    if account is None:
        return [REAL_CLI], env
    if not isinstance(account, str) or not ACCOUNT_RE.fullmatch(account):
        raise ValueError('Invalid Lark account identifier')
    config = json.loads((home / 'plugins/external/lark/state/config.json').read_text())
    settings = config.get('accounts', {}).get(account)
    if not isinstance(settings, dict):
        raise ValueError('Lark account is not configured; refusing to use a different default app')
    overrides = settings.get('cliEnv') or {}
    if not isinstance(overrides, dict) or any(not isinstance(k, str) or not isinstance(v, str)
                                               for k, v in overrides.items()):
        raise ValueError('Lark cliEnv must contain string environment values')
    credential = _channel_credential(home, account)
    command = settings.get('cli') or [REAL_CLI]
    if not isinstance(command, list) or not command or any(not isinstance(arg, str) for arg in command):
        raise ValueError('Invalid Lark CLI command')
    command = list(command)
    env.update(overrides)
    # A default bare lark-cli would resolve to this account launcher again.
    if command[0] == 'lark-cli' or Path(command[0]).resolve() == Path(__file__).resolve():
        command[0] = _resolve_real_cli(env)
    app_id = str(credential['appId'])
    app_secret = str(credential['appSecret'])
    config_dir, home_dir = ensure_lark_cli_store(home, account, command, overrides, app_id, app_secret)
    env['HOME'] = str(home_dir)
    env['LARKSUITE_CLI_CONFIG_DIR'] = str(config_dir)
    env['LARK_CHANNEL'] = '1'
    for key in ('LARK_CHANNEL_CONFIG', 'LARKSUITE_CLI_APP_ID', 'LARKSUITE_CLI_APP_SECRET'):
        env.pop(key, None)
    return command, env


def main() -> int:
    try:
        command, env = account_command(dict(os.environ))
    except (OSError, ValueError, TypeError, AttributeError):
        # Never include environment values or credential-bearing config in diagnostics.
        print('lark-cli: cannot load the Lark channel account configuration; refusing fallback', file=sys.stderr)
        return 2
    os.execvpe(command[0], [*command, *sys.argv[1:]], env)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
