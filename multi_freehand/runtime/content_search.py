"""Store explicitly remembered content and retrieve its original text by similarity."""
import heapq
import sqlite3
from contextlib import closing

import numpy as np

from . import memory


def _connect(home):
    directory = home / "states" / "memory"
    directory.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(directory / "content.sqlite3")
    db.execute("CREATE TABLE IF NOT EXISTS entries (text TEXT NOT NULL, vector BLOB NOT NULL)")
    return db


def _vector(home, text):
    if not isinstance(text, str) or not text.strip():
        raise ValueError("content or query must be nonempty text")
    return np.asarray(memory.plugin_encoder(home)([text.strip()])[0], dtype="float32")


def store(home, text):
    vector = _vector(home, text)
    with closing(_connect(home)) as db, db:
        db.execute("INSERT INTO entries (text, vector) VALUES (?, ?)", (text, vector.tobytes()))


def search(home, query):
    vector = _vector(home, query)
    with closing(_connect(home)) as db:
        scores = ((float(np.frombuffer(blob, dtype="float32") @ vector), text)
                  for text, blob in db.execute("SELECT text, vector FROM entries"))
        best = heapq.nlargest(5, scores)
    return [{"text": text, "similarity": score} for score, text in best]
