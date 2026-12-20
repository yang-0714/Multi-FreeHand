"""Forward instance requests through the locally authenticated ABox CLI."""
import json
import re
import shutil
import subprocess
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit


def request(config, method, path, body):
    box = config.get("box", "")
    root = config.get("instanceRoot", "")
    repo = config.get("repoPath", "/root/Desktop/xiaoyu/Multi-FreeHand")
    port = config.get("runtimePort", 4318)
    name = r"[A-Za-z0-9_][A-Za-z0-9_.-]*"
    if not isinstance(box, str) or not re.fullmatch(f"{name}(/{name})?", box):
        raise ValueError("Configure the target Box in Plugins → ABox.")
    for value in (root, repo):
        if not isinstance(value, str) or not value.startswith("/") or ".." in PurePosixPath(value).parts:
            raise ValueError("Configure absolute instance and repository directories in Plugins → ABox.")
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("runtimePort must be an integer between 1 and 65535")
    cli = shutil.which("abox-cli") or str(Path.home() / ".local/bin/abox-cli")
    timeout = 1830 if urlsplit(path).path == "/api/instance/start" else 90
    args = [cli, "exec", "-b", box, "--cwd", repo, "--",
            "python3", "plugins/backend/abox/bridge.py"]
    payload = dict(root=str(PurePosixPath(root)), port=port, method=method, path=path, body=body)
    proc = subprocess.run(args, input=json.dumps(payload) + "\n",
                          capture_output=True, text=True, timeout=timeout)
    if proc.returncode:
        raise RuntimeError(proc.stderr.strip()[-800:] or proc.stdout.strip()[-400:] or "ABox request failed")
    return json.loads(proc.stdout)
