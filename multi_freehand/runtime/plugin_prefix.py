"""Shared Chat Markdown context and compare-and-swap editing for internal plugins."""

from __future__ import annotations

from . import platform_compat as fcntl
import hashlib
import json
import os
import tempfile
from contextlib import contextmanager
from pathlib import Path

FILENAME = "CHAT_PREFIX.md"


def shared_path(home: Path, plugin_id: str) -> Path:
    return Path(home) / "shared" / "plugins" / plugin_id / FILENAME


def snapshot(path: Path) -> dict:
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return {"content": "", "sha256": None}
    return {"content": data.decode("utf-8"), "sha256": hashlib.sha256(data).hexdigest()}


@contextmanager
def _locked(directory: Path):
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / ".prefix.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _write(path: Path, content: str) -> None:
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".prefix-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def command(home: Path, plugin: dict, args: list[str], stdin_text: str | None = None) -> str:
    if plugin["kind"] != "internal":
        raise ValueError("prefix commands require an internal plugin")
    if len(args) != 2 or args[1] != "chat":
        raise ValueError("usage: prefix-read|prefix-write chat; prefix-write reads JSON from stdin")
    path = shared_path(home, plugin["id"])
    if args[0] == "prefix-read":
        result = snapshot(path)
    else:
        payload = json.loads(stdin_text or "{}")
        if (not isinstance(payload, dict) or "expectedSha256" not in payload
                or not isinstance(payload.get("content"), str)):
            raise ValueError("prefix-write requires content and expectedSha256 (null for a missing file)")
        with _locked(path.parent):
            current = snapshot(path)
            if payload["expectedSha256"] != current["sha256"]:
                raise ValueError("prefix revision conflict; read again and merge your changes")
            _write(path, payload["content"])
            result = snapshot(path)
    return json.dumps(result, ensure_ascii=False) + "\n"


def initialize(home: Path, plugin: dict, bundled_root: Path) -> None:
    """Seed shared state from the installed file (preserving legacy edits) or bundle."""
    if plugin["kind"] != "internal":
        return
    path = shared_path(home, plugin["id"])
    source = Path(plugin["path"]) / FILENAME
    if not source.is_file():
        source = bundled_root / plugin["relative"] / FILENAME
    if not source.is_file():
        return
    with _locked(path.parent):
        if not path.exists():
            _write(path, source.read_bytes().decode("utf-8"))
