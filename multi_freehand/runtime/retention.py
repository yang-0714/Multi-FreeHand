"""Time- and size-based cleanup for traces, events, outputs, and merged archives."""

from __future__ import annotations

import json
import math
import os
import shutil
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, Callable

from . import config as cfg, content_search, memory

DEFAULTS = {
    "trace_days": 14,
    "outputs_days": 7,
    "archive_days": 14,
    "max_home_gb": 10.0,
}

CLEANUP_INTERVAL_S = 3600.0


def _positive_int(value: Any, default: int) -> int:
    return value if type(value) is int and value > 0 else default


def _positive_number(value: Any, default: float) -> float:
    if type(value) in (int, float) and math.isfinite(float(value)) and float(value) > 0:
        return float(value)
    return default


def settings(config: dict[str, Any] | None = None) -> dict[str, Any]:
    raw = config.get("retention") if isinstance(config, dict) else None
    if not isinstance(raw, dict):
        raw = {}
    return {
        "traceDays": _positive_int(raw.get("trace_days"), DEFAULTS["trace_days"]),
        "outputsDays": _positive_int(raw.get("outputs_days"), DEFAULTS["outputs_days"]),
        "archiveDays": _positive_int(raw.get("archive_days"), DEFAULTS["archive_days"]),
        "maxHomeGb": _positive_number(raw.get("max_home_gb"), DEFAULTS["max_home_gb"]),
    }


def _timestamp(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    number = float(value)
    if not math.isfinite(number):
        return 0.0
    return number / 1000.0 if number > 1e11 else number


def _path_bytes(path: Path) -> int:
    if path.is_file():
        try:
            return path.stat().st_size
        except OSError:
            return 0
    if not path.is_dir():
        return 0
    total = 0
    for root, _, files in os.walk(path):
        for name in files:
            try:
                total += os.lstat(os.path.join(root, name)).st_size
            except OSError:
                continue
    return total


def home_bytes(home: Path) -> int:
    return _path_bytes(Path(home))


def _write_replacing(path: Path, lines: list[str]) -> None:
    tmp = path.with_name(path.name + ".tmp")
    mode = None
    try:
        mode = path.stat().st_mode & 0o777
    except OSError:
        pass
    with tmp.open("w", encoding="utf-8") as handle:
        for line in lines:
            handle.write(line if line.endswith("\n") else line + "\n")
    if mode is not None:
        os.chmod(tmp, mode)
    os.replace(tmp, path)


def _compact_trace(trace_dir: Path, cutoff: float) -> bool:
    requests_path = trace_dir / "requests.jsonl"
    blobs_path = trace_dir / "blobs.jsonl"
    if not requests_path.is_file():
        return False
    records: list[dict[str, Any]] = []
    try:
        with requests_path.open(encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(record, dict):
                    records.append(record)
    except OSError:
        return False
    requests = [record for record in records if record.get("kind") == "request"]
    if not requests:
        return False
    kept = next((record for record in requests if _timestamp(record.get("ts")) >= cutoff), None)
    if kept is None:
        for path in (requests_path, blobs_path):
            try:
                path.unlink()
            except FileNotFoundError:
                pass
        return True
    if kept is requests[0]:
        return False

    lists: dict[int, list[str]] = {}
    last: list[str] = []
    for record in requests:
        n = record.get("n")
        keep = record.get("keep")
        add = record.get("add")
        if type(keep) is not int or keep < 0:
            keep = 0
        if not isinstance(add, list):
            add = []
        last = last[:keep] + [item for item in add if isinstance(item, str)]
        if type(n) is int:
            lists[n] = list(last)
    keep_from = kept.get("n")
    if type(keep_from) is not int:
        return False

    referenced: set[str] = set()
    rewritten: list[dict[str, Any]] = []
    for record in records:
        kind = record.get("kind")
        if kind == "request":
            n = record.get("n")
            if type(n) is not int or n < keep_from:
                continue
            item = dict(record)
            if n == keep_from:
                full = lists.get(n, [])
                item["keep"] = 0
                item["add"] = full
                item["items"] = len(full)
            if isinstance(item.get("frame"), str):
                referenced.add(item["frame"])
            for field in ("add", "hints", "inputs"):
                for h in item.get(field) or []:
                    if isinstance(h, str):
                        referenced.add(h)
            rewritten.append(item)
        elif kind == "response":
            n = record.get("n")
            if type(n) is not int or n < keep_from:
                continue
            item = dict(record)
            for h in item.get("output") or []:
                if isinstance(h, str):
                    referenced.add(h)
            rewritten.append(item)
        elif kind == "edit":
            if _timestamp(record.get("ts")) < cutoff:
                continue
            item = dict(record)
            for field in ("removed", "added", "after"):
                for h in item.get(field) or []:
                    if isinstance(h, str):
                        referenced.add(h)
            rewritten.append(item)
        elif kind == "tool_result":
            if _timestamp(record.get("ts")) < cutoff:
                continue
            item = dict(record)
            if isinstance(item.get("result"), str):
                referenced.add(item["result"])
            rewritten.append(item)
        elif kind in ("summary", "refusal"):
            n = record.get("n")
            if (type(n) is int and n >= keep_from) or (
                n is None and _timestamp(record.get("ts")) >= cutoff
            ):
                rewritten.append(record)
        elif _timestamp(record.get("ts")) >= cutoff or (
            type(record.get("n")) is int and record["n"] >= keep_from
        ):
            rewritten.append(record)

    if not rewritten:
        for path in (requests_path, blobs_path):
            try:
                path.unlink()
            except FileNotFoundError:
                pass
        return True
    _write_replacing(
        requests_path,
        [json.dumps(record, ensure_ascii=False, separators=(",", ":")) for record in rewritten],
    )
    if blobs_path.is_file():
        kept_blobs: list[str] = []
        try:
            with blobs_path.open(encoding="utf-8") as handle:
                for line in handle:
                    if not line.startswith('{"h":"'):
                        continue
                    if line[6:70] in referenced:
                        kept_blobs.append(line)
        except OSError:
            return True
        _write_replacing(blobs_path, kept_blobs)
    return True


def _compact_events(path: Path, cutoff: float) -> bool:
    if not path.is_file():
        return False
    kept: list[str] = []
    removed = False
    try:
        with path.open(encoding="utf-8") as handle:
            for line in handle:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    record = json.loads(stripped)
                except json.JSONDecodeError:
                    kept.append(line)
                    continue
                if isinstance(record, dict) and _timestamp(record.get("ts")) < cutoff:
                    removed = True
                    continue
                kept.append(line)
    except OSError:
        return False
    if not removed:
        return False
    _write_replacing(path, kept)
    return True


def _cleanup_outputs(outputs_dir: Path, cutoff: float) -> tuple[int, int]:
    if not outputs_dir.is_dir():
        return 0, 0
    freed = 0
    count = 0
    for root, _, files in os.walk(outputs_dir):
        for name in files:
            path = Path(root) / name
            try:
                stat = path.stat()
            except OSError:
                continue
            if stat.st_mtime < cutoff:
                try:
                    path.unlink()
                    freed += stat.st_size
                    count += 1
                except OSError:
                    continue
    return freed, count


def _run_guarded(
    guard: Callable[[str, Callable[[], Any]], Any] | None,
    agent_id: str,
    action: Callable[[], Any],
) -> bool:
    if guard is None:
        action()
        return True
    return bool(guard(agent_id, action))


def _trace_requests(trace_dir: Path) -> list[float]:
    path = trace_dir / "requests.jsonl"
    if not path.is_file():
        return []
    timestamps: list[float] = []
    try:
        with path.open(encoding="utf-8") as handle:
            for line in handle:
                if '"kind":"request"' not in line:
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(record, dict) and record.get("kind") == "request":
                    timestamps.append(_timestamp(record.get("ts")))
    except OSError:
        return []
    return timestamps


def _enforce_cap(
    home: Path,
    conf: dict[str, Any],
    guard: Callable[[str, Callable[[], Any]], Any] | None,
    report: dict[str, Any],
) -> None:
    cap = int(float(conf["maxHomeGb"]) * (1024 ** 3))
    if cap <= 0:
        return
    size = home_bytes(home)
    if size <= cap:
        return
    states = home / "states"
    if not states.is_dir():
        return

    archives = []
    for state in states.iterdir():
        merged = state / "merged"
        if merged.is_dir():
            for archive in merged.iterdir():
                if archive.is_dir():
                    try:
                        archives.append((archive.stat().st_mtime, archive))
                    except OSError:
                        continue
    for _, archive in sorted(archives):
        if size <= cap:
            break
        freed = _path_bytes(archive)
        shutil.rmtree(archive, ignore_errors=True)
        report["archives"] += 1
        report["bytes"] += freed
        size -= freed

    if size > cap:
        outputs = []
        for state in states.iterdir():
            if not state.is_dir():
                continue
            outputs_dir = state / "session" / "log" / "outputs"
            if not outputs_dir.is_dir():
                continue
            for root, _, files in os.walk(outputs_dir):
                for name in files:
                    path = Path(root) / name
                    try:
                        stat = path.stat()
                    except OSError:
                        continue
                    outputs.append((stat.st_mtime, path, state.name, stat.st_size))
        for _, path, agent_id, file_size in sorted(outputs):
            if size <= cap:
                break
            def remove(path: Path = path) -> None:
                try:
                    path.unlink()
                except FileNotFoundError:
                    pass
            if _run_guarded(guard, agent_id, remove):
                report["outputs"] += 1
                report["bytes"] += file_size
                size -= file_size

    if size <= cap:
        return

    entries: list[tuple[Path, Path, str | None]] = []
    for state in states.iterdir():
        if not state.is_dir():
            continue
        if (state / "trace").is_dir() or (state / "events.jsonl").is_file():
            entries.append((state, state / "trace", state.name))
        merged = state / "merged"
        if merged.is_dir():
            for archive in merged.iterdir():
                if archive.is_dir() and (
                    (archive / "trace").is_dir() or (archive / "events.jsonl").is_file()
                ):
                    entries.append((archive, archive / "trace", None))
    timestamps: list[float] = []
    for _, trace_dir, _ in entries:
        timestamps.extend(_trace_requests(trace_dir))
    if not timestamps:
        return
    timestamps.sort()
    tried: set[float] = set()
    for fraction in (0.1, 0.25, 0.5, 0.75, 0.9, 0.99):
        if size <= cap:
            break
        cutoff = timestamps[min(len(timestamps) - 1, int(len(timestamps) * fraction))]
        if cutoff in tried:
            continue
        tried.add(cutoff)
        for base, trace_dir, agent_id in entries:
            if size <= cap:
                break
            def compact(base: Path = base, trace_dir: Path = trace_dir, cutoff: float = cutoff) -> None:
                if trace_dir.is_dir() and _compact_trace(trace_dir, cutoff):
                    report["traces"] += 1
                if _compact_events(base / "events.jsonl", cutoff):
                    report["events"] += 1
            if agent_id is None:
                compact()
            else:
                _run_guarded(guard, agent_id, compact)
        new_size = home_bytes(home)
        report["bytes"] += max(0, size - new_size)
        size = new_size


def cleanup(
    home: Path,
    *,
    now: float | None = None,
    config: dict[str, Any] | None = None,
    guard: Callable[[str, Callable[[], Any]], Any] | None = None,
) -> dict[str, Any]:
    home = Path(home)
    current = cfg.now() if now is None else float(now)
    config = cfg.read_config(home) if config is None else config
    conf = settings(config)
    trace_cutoff = current - conf["traceDays"] * 86400
    outputs_cutoff = current - conf["outputsDays"] * 86400
    archive_cutoff = current - conf["archiveDays"] * 86400
    report: dict[str, Any] = defaultdict(int)

    states = home / "states"
    if not states.is_dir():
        return dict(report)
    memory_cfg = memory.settings(config.get("memory"))
    if (states / "memory" / "graph.sqlite3").is_file():
        memory.service(home).graph.expire(memory_cfg, current)
    if (states / "memory" / "content.sqlite3").is_file():
        content_search.expire(home, memory.expiry_cutoff(memory_cfg, current))
    for state in sorted(states.iterdir()):
        if not state.is_dir():
            continue
        agent_id = state.name

        def clean_active(
            state: Path = state,
            agent_id: str = agent_id,
        ) -> None:
            if _compact_events(state / "events.jsonl", trace_cutoff):
                report["events"] += 1
            trace_dir = state / "trace"
            if trace_dir.is_dir() and _compact_trace(trace_dir, trace_cutoff):
                report["traces"] += 1
            freed, count = _cleanup_outputs(state / "session" / "log" / "outputs", outputs_cutoff)
            report["bytes"] += freed
            report["outputs"] += count

        _run_guarded(guard, agent_id, clean_active)
        merged = state / "merged"
        if not merged.is_dir():
            continue
        for archive in sorted(merged.iterdir()):
            if not archive.is_dir():
                continue
            try:
                age_time = archive.stat().st_mtime
            except OSError:
                continue
            if age_time < archive_cutoff:
                freed = _path_bytes(archive)
                shutil.rmtree(archive, ignore_errors=True)
                report["archives"] += 1
                report["bytes"] += freed
                continue
            if _compact_events(archive / "events.jsonl", trace_cutoff):
                report["events"] += 1
            trace_dir = archive / "trace"
            if trace_dir.is_dir() and _compact_trace(trace_dir, trace_cutoff):
                report["traces"] += 1

    report["sizeBeforeCap"] = home_bytes(home)
    _enforce_cap(home, conf, guard, report)
    report["sizeAfter"] = home_bytes(home)
    return dict(report)
