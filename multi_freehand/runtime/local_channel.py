"""内置 Local 渠道的本地回信。Web 与 runtime 可跨进程读取和清理。"""
from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path

from . import config as cfg

DEFAULT_DELIVERY = "remind"


def archive(home, chat_id, account, peer, delivery, body):
    path = cfg.state_dir(home, chat_id) / "local/messages.jsonl"
    now = int(time.time() * 1000)
    rows = cfg.read_jsonl(path)
    kept = [r for r in rows if isinstance(r.get("at"), int) and r["at"] >= now - 86_400_000]
    record = dict(at=now, account=account, id=None, peer=peer, sender=peer,
                  scope="user", delivery=delivery, raw=body)
    if len(kept) == len(rows):
        cfg.append_jsonl(path, record)
    else:
        cfg.write_text(path, "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in [*kept, record]))


@contextmanager
def _store(home: Path):
    path = home / "runtime/local.sqlite3"
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=30)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS replies (job TEXT PRIMARY KEY NOT NULL, record TEXT NOT NULL)")
        yield db


def deliver(home, request):
    with _store(home) as db:
        db.execute("BEGIN IMMEDIATE")
        job = request["id"]
        if db.execute("SELECT 1 FROM replies WHERE job=?", (job,)).fetchone():
            return
        deadline = request.get("deadline_at")
        if deadline is not None and deadline <= time.time():
            raise TimeoutError("Local reply timed out")
        record = {key: request.get(key) for key in ("source", "target", "channel", "account", "peer", "message")}
        text = record["message"].get("text")
        if not isinstance(text, str) or not text.strip():
            raise ValueError("Local reply requires text")
        record["at"] = int(time.time() * 1000)
        db.execute("INSERT INTO replies VALUES (?,?)", (job, json.dumps(record, ensure_ascii=False)))


def replies(home):
    with _store(home) as db:
        return [dict(json.loads(r), id=job) for job, r in
                db.execute("SELECT job, record FROM replies WHERE job IS NOT NULL ORDER BY rowid")]


def clear(home, account, agent_id):
    prefix = f"channel:local:{account}"
    with _store(home) as db:
        db.execute("BEGIN IMMEDIATE")
        ids = []
        for key, raw in db.execute("SELECT rowid,record FROM replies"):
            row = json.loads(raw)
            if (row.get("source") == "agent:" + agent_id or row.get("target") == prefix
                    or str(row.get("target", "")).startswith(prefix + ":")):
                ids.append((key,))
        db.executemany("DELETE FROM replies WHERE rowid=?", ids)
