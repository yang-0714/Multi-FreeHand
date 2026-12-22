#!/usr/bin/env python3
"""Run the account's bilibili_api Python interpreter in the current credential sandbox."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import auth  # noqa: E402
import device as device_mod  # noqa: E402


def main() -> int:
    env = dict(os.environ)
    try:
        context = auth.account_sandbox(env)
    except (OSError, ValueError, TypeError, AttributeError):
        print(
            "bili-python: cannot load the Bilibili channel account configuration; refusing fallback",
            file=sys.stderr,
        )
        return 2
    if context is None:
        print("bili-python: only available in a configured Bilibili chat account", file=sys.stderr)
        return 2
    _home, _account, settings, sandbox_home = context
    interpreter = auth.python_command(settings, env)
    credential_file = sandbox_home / ".bilibili-cli" / "credential.json"
    device_file = _home / "states" / "plugins" / "bili" / "accounts" / f"{_account}.device.json"
    try:
        credential_data = json.loads(credential_file.read_text(encoding="utf-8"))
        if isinstance(credential_data, dict):
            device_mod.ensure(device_file, credential_data, fetch_ticket=False)
    except Exception:  # noqa: BLE001
        pass
    env["HOME"] = str(sandbox_home)
    env["BILI_CREDENTIAL_FILE"] = str(credential_file)
    env["BILI_DEVICE_FILE"] = str(device_file)
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(HERE) + (os.pathsep + existing if existing else "")
    os.execvpe(interpreter, [interpreter, *sys.argv[1:]], env)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
