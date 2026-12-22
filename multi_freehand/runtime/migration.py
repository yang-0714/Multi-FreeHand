"""将旧 home 迁入新的归属目录；遇到冲突保留源文件。"""
from . import platform_compat as fcntl
from pathlib import Path


def relocate(source: Path, target: Path):
    if not source.exists() and not source.is_symlink():
        return
    if not target.exists() and not target.is_symlink():
        target.parent.mkdir(parents=True, exist_ok=True)
        source.rename(target)
    elif source.is_dir() and target.is_dir() and not source.is_symlink() and not target.is_symlink():
        for child in source.iterdir():
            relocate(child, target / child.name)
        source.rmdir()
    else:
        raise ValueError(f"Migration conflict: {source} -> {target}; both files retained")


def migrate_layout(home: Path):
    if not home.is_dir():
        raise ValueError(f"Instance directory not found: {home}")
    with (home / ".runtime.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("Stop the instance before migrating it") from None
        _move_files(home)


def _move_files(home: Path):
    old = home / "state"
    relocate(old / "runtime", home / "runtime")
    skills = home / "skills"
    agents = home / "agents"
    if skills.exists():
        for entry in skills.iterdir():
            dest = agents / entry.name
            if not (dest / "record.json").exists():
                continue
            for file in entry.iterdir():
                if file.is_dir() and (file / "SKILL.md").is_file():
                    relocate(file, dest / "skills" / file.name)
                else:
                    relocate(file, dest / ("skills/initial/SKILL.md" if file.name == "SKILL.md" else file.name))
            entry.rmdir()
        if not any(skills.iterdir()):
            skills.rmdir()
    for record in agents.glob("*/record.json"):
        folder = record.parent
        state = home / "states" / folder.name
        relocate(folder / "state", state)
        for name, new in ((".session.trace", "trace"), ("session", "session"), ("running", "running"),
                          ("events.jsonl", "events.jsonl")):
            relocate(folder / name, state / new)
        relocate(state / "session/transcript.json", folder / "transcript.json")
        for name, target_name in (("lark/recent-sends.json", "recent-sends.json"),
                                  ("lark/.recent-sends.lock", ".recent-sends.lock"),
                                  ("bili/followings.json", "followings.json"),
                                  ("bili/.followings.lock", ".followings.lock")):
            relocate(folder / name, state / target_name)
        relocate(record, state / "record.json")
    from . import plugin_registry
    for plugin in plugin_registry.list_plugins(home):
        dest = plugin["path"] / "state"
        name = plugin["id"]
        relocate(old / name, dest)
        relocate(old / "channels" / name, dest / "accounts")
        relocate(home / "channels" / name, dest)
    for path in (old / "channels", old, home / "channels"):
        if path.is_dir() and not any(path.iterdir()):
            path.rmdir()
