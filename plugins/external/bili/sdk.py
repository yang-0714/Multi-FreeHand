#!/usr/bin/env python3
"""Run the account's bilibili_api Python interpreter in the current credential sandbox."""
from __future__ import annotations

import os
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import auth  # noqa: E402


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
    env["HOME"] = str(sandbox_home)
    env["BILI_CREDENTIAL_FILE"] = str(sandbox_home / ".bilibili-cli" / "credential.json")
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(HERE) + (os.pathsep + existing if existing else "")
    os.execvpe(interpreter, [interpreter, *sys.argv[1:]], env)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
