"""为绑定到当前渠道的 Chat 补齐缺少的模板文件。"""
import json
import sys
from pathlib import Path


def initialize(plugin: Path, payload: dict, state: bool) -> None:
    record = payload["agent"]
    if record["kind"] != "chat" or record["channel"] != plugin.name:
        return
    folder = Path(payload["stateDir" if state else "agentDir"]) / plugin.name
    folder.mkdir(parents=True, exist_ok=True)
    templates = plugin / ("state-files" if state else "chat-files") / plugin.name
    for source in templates.rglob("*"):
        if not source.is_file():
            continue
        dest = folder / source.relative_to(templates)
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            with dest.open("xb") as out:
                out.write(source.read_bytes())
        except FileExistsError:
            pass


if __name__ == "__main__":
    initialize(Path.cwd(), json.load(sys.stdin), sys.argv[1:] == ["state"])
