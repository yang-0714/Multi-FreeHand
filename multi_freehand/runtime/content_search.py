"""Store explicitly remembered content and retrieve its original text by similarity."""
import heapq
import sqlite3
import time
from contextlib import closing

from . import memory


def _connect(home):
    directory = home / "states" / "memory"
    directory.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(directory / "content.sqlite3")
    db.execute("BEGIN IMMEDIATE")
    db.execute("CREATE TABLE IF NOT EXISTS entries (text TEXT NOT NULL, vector BLOB NOT NULL, last_hit REAL NOT NULL)")
    if "last_hit" not in {row[1] for row in db.execute("PRAGMA table_info(entries)")}:
        # Old entries have no access history. Give them one full retention period.
        db.execute("ALTER TABLE entries ADD COLUMN last_hit REAL NOT NULL DEFAULT 0")
        db.execute("UPDATE entries SET last_hit=?", (time.time(),))
    db.execute("CREATE INDEX IF NOT EXISTS content_last_hit ON entries(last_hit)")
    db.commit()
    return db


def _vector(home, text):
    import numpy as np

    if not isinstance(text, str) or not text.strip():
        raise ValueError("content or query must be nonempty text")
    return np.asarray(memory.plugin_encoder(home)([text.strip()])[0], dtype="float32")


def store(home, text):
    vector = _vector(home, text)
    with closing(_connect(home)) as db, db:
        db.execute("INSERT INTO entries (text, vector, last_hit) VALUES (?, ?, ?)", (text, vector.tobytes(), time.time()))


def replace(home, old, new):
    """Replace exact stored text, coalescing duplicates; a miss never inserts."""
    if not isinstance(old, list) or not old or not all(isinstance(t, str) and t.strip() for t in old):
        raise ValueError("supply one or more complete old texts")
    vector = _vector(home, new)
    with closing(_connect(home)) as db, db:
        now = time.time()
        db.execute("DELETE FROM entries WHERE last_hit < ?", (memory.expiry_cutoff(memory.instance_settings(home), now),))
        count = db.executemany("DELETE FROM entries WHERE text=?", [(t,) for t in dict.fromkeys(old)]).rowcount
        if count:
            db.execute("DELETE FROM entries WHERE text=?", (new,))
            db.execute("INSERT INTO entries(text,vector,last_hit) VALUES(?,?,?)", (new,vector.tobytes(),now))
        return count


def expire(home, cutoff):
    with closing(_connect(home)) as db, db:
        db.execute("DELETE FROM entries WHERE last_hit < ?", (cutoff,))


def search(home, query):
    import numpy as np

    vector = _vector(home, query)
    cfg = memory.instance_settings(home)
    with closing(_connect(home)) as db, db:
        now = time.time()
        db.execute("DELETE FROM entries WHERE last_hit < ?", (memory.expiry_cutoff(cfg, now),))
        scores = ((float(np.frombuffer(blob, dtype="float32") @ vector), text, rowid)
                  for rowid, text, blob in db.execute("SELECT rowid, text, vector FROM entries"))
        best = heapq.nlargest(5, scores)
        db.executemany("UPDATE entries SET last_hit=? WHERE rowid=?", [(now, rowid) for _, _, rowid in best])
    return [{"text": text, "similarity": score} for score, text, _ in best]
