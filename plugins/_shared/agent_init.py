"""为绑定到当前渠道的 Chat 补齐缺少的模板文件。"""
import json
import sys
from pathlib import Path


def _copy_missing(source_root: Path, target_root: Path) -> None:
    for source in source_root.rglob("*"):
        if not source.is_file():
            continue
        dest = target_root / source.relative_to(source_root)
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            with dest.open("xb") as out:
                out.write(source.read_bytes())
        except FileExistsError:
            pass


def initialize(plugin: Path, payload: dict, state: bool) -> None:
    record = payload["agent"]
    if record["kind"] != "chat" or record["channel"] != plugin.name:
        return
    folder = Path(payload["stateDir" if state else "agentDir"]) / plugin.name
    folder.mkdir(parents=True, exist_ok=True)
    templates = plugin / ("state-files" if state else "chat-files") / plugin.name
    _copy_missing(templates, folder)
    if not state:
        # 插件随包提供的 skill 安装到绑定 Chat 的 skills/，已有文件保留用户编辑。
        _copy_missing(plugin / "skills", Path(payload["agentDir"]) / "skills")


if __name__ == "__main__":
    initialize(Path.cwd(), json.load(sys.stdin), sys.argv[1:] == ["state"])
