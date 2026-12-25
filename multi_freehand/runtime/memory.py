"""Local trajectory memory. Its write boundary is a batch of text triples."""
from __future__ import annotations

import json
import logging
import math
import runpy
import re
import sqlite3
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from pathlib import Path

DEFAULTS = {"enabled": True, "input_radius": 0.18, "output_radius": 0.16,
            "min_result_similarity": 0.55, "temperature": 0.1, "width": 3,
            "depth": 3, "neighbors": 64}
TTL = 30 * 86400


def settings(options=None):
    if options is None:
        options = {}
    if not isinstance(options, dict) or options.keys() - DEFAULTS.keys():
        raise ValueError("unknown or invalid memory settings")
    cfg = {**DEFAULTS, **options}
    if type(cfg["enabled"]) is not bool:
        raise ValueError("memory.enabled must be boolean")
    for key in ("width", "depth", "neighbors"):
        if type(cfg[key]) is not int or cfg[key] < 1:
            raise ValueError(f"memory.{key} must be a positive integer")
    for key, low, high in (("input_radius", 0, 2), ("output_radius", 0, 2),
                           ("min_result_similarity", -1, 1), ("temperature", 0, math.inf)):
        value = cfg[key]
        if type(value) not in (int, float) or not math.isfinite(value) or not low <= value <= high:
            raise ValueError(f"invalid memory.{key}")
    if cfg["temperature"] == 0:
        raise ValueError("memory.temperature must be positive")
    return cfg


def label(texts, representative):
    """Common contiguous token runs supported by a majority of descriptions."""
    if len(set(texts)) == 1:
        return texts[0][:160]
    terms = re.compile(r"[\u3400-\u9fff]|[\w]+|[^\w\s]", re.UNICODE)
    counts = Counter()
    for text in texts:
        tokens = [m.group().lower() for m in terms.finditer(text[:320])]
        counts.update({tuple(tokens[i:j]) for i in range(len(tokens))
                       for j in range(i+2, min(i+12,len(tokens))+1)})
    matches = list(terms.finditer(representative[:320]))
    words = [m.group().lower() for m in matches]
    spans = []
    i = 0
    while i < len(words):
        end = next((j for j in range(min(i+12,len(words)),i+1,-1)
                    if counts[tuple(words[i:j])] > len(texts)/2), None)
        if end is None:
            i += 1
        else:
            spans.append(representative[matches[i].start():matches[end-1].end()])
            i = end
    return (" … ".join(spans) or representative)[:160]


class Graph:
    def __init__(self, directory, encode):
        self.encode = encode
        directory.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(directory / "graph.sqlite3", check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS edges(id INTEGER PRIMARY KEY AUTOINCREMENT,
          input TEXT, result TEXT, output TEXT, x BLOB, r BLOB, y BLOB,
          hit_x REAL, hit_r REAL, hit_y REAL);
        CREATE INDEX IF NOT EXISTS expiry ON edges(min(hit_x,hit_r,hit_y));
        CREATE TABLE IF NOT EXISTS pending(id INTEGER PRIMARY KEY, triples TEXT NOT NULL);
        """)
        self.lock = threading.RLock()
        self.index = None

    def insert(self, triples, job=None):
        import numpy as np
        rows = []
        for x,r,y in triples:
            vectors = [np.asarray(v, dtype="float32").tobytes() for v in self.encode((x,r,y))]
            rows.append((x,r,y,*vectors,*([time.time()]*3)))
        with self.lock, self.db:
            self.db.executemany("INSERT INTO edges(input,result,output,x,r,y,hit_x,hit_r,hit_y) VALUES(?,?,?,?,?,?,?,?,?)", rows)
            if job is not None:
                self.db.execute("DELETE FROM pending WHERE id=?", (job,))
            self.index = None

    def expire(self, now=None):
        with self.lock, self.db:
            if self.db.execute("DELETE FROM edges WHERE min(hit_x,hit_r,hit_y)<=?",
                               ((time.time() if now is None else now) - TTL,)).rowcount:
                self.index = None

    def _index(self):
        import hnswlib
        import numpy as np
        if self.index is None:
            rows = list(self.db.execute("SELECT id,x FROM edges ORDER BY id"))
            if not rows:
                return None
            vectors = np.stack([np.frombuffer(v, dtype="float32") for _,v in rows])
            self.index = hnswlib.Index(space="cosine", dim=vectors.shape[1])
            self.index.init_index(max_elements=len(rows), ef_construction=100, M=16)
            self.index.add_items(vectors, [i for i,_ in rows])
        return self.index

    def _choices(self, source, result, cfg):
        import numpy as np
        idx = self.index
        k = min(idx.get_current_count(), cfg["neighbors"])
        idx.set_ef(max(50,k))
        ids, distances = idx.knn_query(source, k=k)
        selected = sorted(int(i) for i,d in zip(ids[0], distances[0]) if d <= cfg["input_radius"])
        if not selected:
            return []
        sql = "SELECT id,output,r,y FROM edges WHERE id IN (" + ",".join("?"*len(selected)) + ") ORDER BY id"
        rows = list(self.db.execute(sql, selected))
        now = time.time()
        fields = "hit_x=?,hit_y=?" + (",hit_r=?" if result is not None else "")
        self.db.executemany("UPDATE edges SET "+fields+" WHERE id=?",
                            [(*([now]*fields.count("?")), i) for i in selected])
        ys = np.stack([np.frombuffer(row[3],dtype="float32") for row in rows])
        rs = np.stack([np.frombuffer(row[2],dtype="float32") for row in rows])
        # Complete-link cosine distance; merge the closest eligible pair.
        distances = 1 - ys @ ys.T
        np.fill_diagonal(distances, np.inf)
        groups = {i:[i] for i in range(len(rows))}
        while True:
            a,b = np.unravel_index(distances.argmin(),distances.shape)
            if distances[a,b] > cfg["output_radius"]:
                break
            groups[a].extend(groups.pop(b))
            col = np.maximum(distances[a],distances[b])
            distances[a,:] = distances[:,a] = col
            distances[b,:] = distances[:,b] = np.inf
        choices = []
        for members in groups.values():
            y = ys[members].mean(axis=0)
            y = y / max(float(np.linalg.norm(y)),1e-12)
            if result is None:
                score = math.log(len(members))
            else:
                r = rs[members].mean(axis=0)
                sim = float(result @ r) / max(float(np.linalg.norm(r)),1e-12)
                if sim < cfg["min_result_similarity"]:
                    continue
                score = sim / cfg["temperature"]
            texts = [rows[i][1] for i in members]
            choices.append((score,y,label(texts,texts[int((ys[members] @ y).argmax())])))
        if not choices:
            return []
        peak = max(v[0] for v in choices)
        normalizer = peak + math.log(sum(math.exp(v[0]-peak) for v in choices))
        return [(s-normalizer,y,t) for s,y,t in choices]

    def query(self, input_text, tool_result, cfg):
        width,depth = cfg["width"],cfg["depth"]
        self.expire()
        with self.lock:
            if self._index() is None:
                return []
        x,r = self.encode([input_text,tool_result])
        with self.lock, self.db:
            if self._index() is None:
                return []
            beam = [(0., x, ())]
            for hop in range(depth):
                candidates = []
                for score, source, path in beam:
                    if source is None or (path and path[-1] == "finish"):
                        candidates.append((score, None, path))
                        continue
                    choices = self._choices(source,r if hop==0 else None,cfg)
                    if not choices and path:
                        candidates.append((score, None, path))
                    candidates.extend((score+s,y,(*path,t)) for s,y,t in choices)
                beam = sorted(candidates, key=lambda a: -a[0])[:width]
                if all(source is None for _, source, _ in beam):
                    break
            return list(dict.fromkeys(" → ".join(path) for _, _, path in beam if path))


class Memory:
    """A durable inbox of triples. Encoding happens outside the caller's thread."""
    def __init__(self, home):
        self.graph = Graph(home / "states" / "memory", lambda texts: plugin_encoder(home)(texts))
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="trajectory-memory")
        self.pool.submit(self.drain)

    def enqueue(self, triples):
        with self.graph.lock, self.graph.db:
            self.graph.db.execute("INSERT INTO pending(triples) VALUES(?)", (json.dumps(triples,ensure_ascii=False),))
        self.pool.submit(self.drain)

    def drain(self):
        try:
            self.graph.expire()
            while True:
                with self.graph.lock:
                    job = self.graph.db.execute("SELECT id,triples FROM pending ORDER BY id LIMIT 1").fetchone()
                if job is None:
                    return
                self.graph.insert(json.loads(job[1]), job[0])
        except Exception:
            logging.getLogger(__name__).exception("trajectory memory write failed; request remains queued")


@lru_cache(maxsize=8)
def plugin_encoder(home):
    from multi_freehand.runtime.plugin_registry import require_plugin
    plugin = require_plugin(home, "bekko")
    return runpy.run_path(str(plugin["path"] / "embedding.py"))["encode"]


_services = {}
_service_lock = threading.Lock()


def service(root):
    with _service_lock:
        if root not in _services:
            _services[root] = Memory(root)
        return _services[root]
