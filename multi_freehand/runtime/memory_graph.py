"""SQLite-backed graph of observed transitions and cosine-neighborhood search."""
from __future__ import annotations

import json
import math
import re
import sqlite3
import threading
import time
from collections import Counter
from dataclasses import dataclass

import hnswlib
import numpy as np

from .memory import DEFAULTS

# A proactive hint has a higher bar than a user-initiated search for comparable cases.
HINT_MIN_SIMILARITY = 0.25
HINT_LIMIT = 2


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


def output_clusters(vectors, radius):
    # Complete-link cosine distance; merge the closest eligible pair.
    distances = 1 - vectors @ vectors.T
    np.fill_diagonal(distances, np.inf)
    groups = {i:[i] for i in range(len(vectors))}
    while True:
        a,b = np.unravel_index(distances.argmin(),distances.shape)
        if distances[a,b] > radius:
            break
        groups[a].extend(groups.pop(b))
        col = np.maximum(distances[a],distances[b])
        distances[a,:] = distances[:,a] = col
        distances[b,:] = distances[:,b] = np.inf
    return groups.values()


def unit_mean(vectors):
    center = vectors.mean(axis=0)
    return center / max(float(np.linalg.norm(center)), 1e-12)


@dataclass
class Target:
    center: np.ndarray
    texts: list[str]
    vectors: np.ndarray
    ids: tuple[int, ...]


@dataclass(frozen=True)
class FirstHop:
    center: np.ndarray
    ids: tuple[int, ...]
    similarities: np.ndarray


class Graph:
    def __init__(self, directory, encode):
        self.encode = encode
        directory.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(directory / "graph.sqlite3", check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS edges(id INTEGER PRIMARY KEY AUTOINCREMENT,
          input TEXT, result TEXT, output TEXT, x BLOB, r BLOB, y BLOB,
          hit_x REAL, hit_r REAL, hit_y REAL, learned INTEGER NOT NULL DEFAULT 0,
          weight REAL NOT NULL DEFAULT 0.5, protected INTEGER NOT NULL DEFAULT 0);
        DROP INDEX IF EXISTS expiry;
        CREATE INDEX IF NOT EXISTS last_hit ON edges(max(hit_x,hit_r,hit_y));
        CREATE TABLE IF NOT EXISTS pending(id INTEGER PRIMARY KEY, triples TEXT NOT NULL);
        """)
        columns = {r[1] for r in self.db.execute("PRAGMA table_info(edges)")}
        for name, spec in (("learned","INTEGER NOT NULL DEFAULT 0"), ("weight","REAL NOT NULL DEFAULT 0.5"),
                           ("protected","INTEGER NOT NULL DEFAULT 0")):
            if name not in columns:
                self.db.execute(f"ALTER TABLE edges ADD COLUMN {name} {spec}")
        self.db.execute("CREATE INDEX IF NOT EXISTS learned_edges ON edges(id) WHERE learned=1")
        self.lock = threading.RLock()
        self.index = None

    def enqueue(self, triples):
        payload = json.dumps(triples, ensure_ascii=False)
        with self.lock, self.db:
            self.db.execute("INSERT INTO pending(triples) VALUES(?)", (payload,))

    def next_job(self):
        with self.lock:
            row = self.db.execute("SELECT id, triples FROM pending ORDER BY id LIMIT 1").fetchone()
        return (row[0], json.loads(row[1])) if row else None

    def insert(self, triples, job=None, *, learned=False, cfg=None):
        """Encode outside the lock; commit the edges and queue acknowledgement together."""
        cfg = DEFAULTS if cfg is None else cfg
        w = cfg["initial_weight"]
        rows = []
        for x,r,y in triples:
            vectors = [np.asarray(v, dtype="float32").tobytes() for v in self.encode((x,r,y))]
            rows.append((x,r,y,*vectors,*([time.time()]*3),int(learned),w,int(w >= cfg["protect_weight"])))
        with self.lock, self.db:
            self.db.executemany("INSERT INTO edges(input,result,output,x,r,y,hit_x,hit_r,hit_y,learned,weight,protected) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", rows)
            if job is not None:
                self.db.execute("DELETE FROM pending WHERE id=?", (job,))
            self.index = None

    def expire(self, cfg, now=None):
        now = time.time() if now is None else now
        low, high = cfg["delete_weight"], cfg["protect_weight"]
        shortest = 86400 * cfg["ttl_days"] * cfg["ttl_min_factor"]
        slope = 86400 * cfg["ttl_days"] * (cfg["ttl_max_factor"] - cfg["ttl_min_factor"]) / (high-low)
        with self.lock, self.db:
            # A changed Web threshold can release a protected sample even without feedback.
            self.db.execute("UPDATE edges SET protected=0, hit_x=? WHERE protected=1 AND weight<?", (now, high))
            self.db.execute("UPDATE edges SET protected=1 WHERE protected=0 AND weight>=?", (high,))
            if self.db.execute("""DELETE FROM edges WHERE weight<? OR
                    (protected=0 AND max(hit_x,hit_r,hit_y) < ? - (? + (weight-?) * ?))""",
                    (low, now, shortest, low, slope)).rowcount:
                self.index = None

    def _index(self):
        if self.index is None:
            rows = list(self.db.execute("SELECT id,x,learned FROM edges ORDER BY id"))
            if not rows:
                return None
            vectors = np.stack([np.frombuffer(v, dtype="float32") for _,v,_ in rows])
            self.index = hnswlib.Index(space="cosine", dim=vectors.shape[1])
            self.index.init_index(max_elements=len(rows), ef_construction=100, M=16)
            self.index.add_items(vectors, [i for i,_,_ in rows])
            self.learned_ids = {i for i,_,learned in rows if learned}
        return self.index

    def patterns(self, text, cfg):
        """Display stored transitions, grouping identical observations without touching TTL."""
        if not isinstance(text, str) or not text.strip():
            raise ValueError("pattern filter must be nonempty text")
        with self.lock:
            self.expire(cfg)
            rows = self.db.execute("""
                SELECT min(id), input, result, output, count(*) FROM edges
                WHERE instr(input, ?) OR instr(result, ?) OR instr(output, ?)
                GROUP BY input, result, output ORDER BY min(id)
            """, (text, text, text))
            return [dict(id=i, input=x, tool_result=r, output=y, samples=n) for i,x,r,y,n in rows]

    def forget(self, pattern_id):
        if type(pattern_id) is not int or not 0 < pattern_id < 2**63:
            raise ValueError("pattern id must be a positive SQLite integer")
        with self.lock, self.db:
            removed = self.db.execute("""
                DELETE FROM edges WHERE (input, result, output) = (
                    SELECT input, result, output FROM edges WHERE id = ?
                )
            """, (pattern_id,)).rowcount
            if removed:
                self.index = None
            return removed

    def _neighbors(self, source, cfg, *, learned_only=False):
        idx = self.index
        k = min(len(self.learned_ids) if learned_only else idx.get_current_count(), cfg["neighbors"])
        if k == 0:
            return []
        idx.set_ef(max(50,k))
        options = {"filter": self.learned_ids.__contains__, "num_threads": 1} if learned_only else {}
        ids, distances = idx.knn_query(source, k=k, **options)
        return [(int(i), float(d)) for i, d in zip(ids[0], distances[0])]

    def cases(self, text, cfg, *, learned_only=False):
        """Return observed transitions for comparison, without inferring a path."""
        if not isinstance(text, str) or not text.strip():
            raise ValueError("case description must be nonempty text")
        self.expire(cfg)
        with self.lock:
            if learned_only and not self.db.execute("SELECT 1 FROM edges WHERE learned=1 LIMIT 1").fetchone():
                return []
            if self._index() is None:
                return []
        vector, = self.encode([text.strip()])
        with self.lock, self.db:
            if self._index() is None:
                return []
            distances = dict(self._neighbors(vector, cfg, learned_only=learned_only))
            if not distances:
                return []
            slots = ",".join("?" for _ in distances)
            rows = self.db.execute(f"SELECT id,input,result,output,r FROM edges WHERE id IN ({slots})", tuple(distances))
            ranked = []
            for i, action, condition, successor, blob in rows:
                score = (1 - distances[i] + float(vector @ np.frombuffer(blob, dtype="float32"))) / 2
                ranked.append((score, i, (action, condition, successor)))
            selected = {}
            for score, i, triple in sorted(ranked, reverse=True):
                if learned_only and score < HINT_MIN_SIMILARITY:
                    break
                selected.setdefault(triple, (i, score))
                if len(selected) == (HINT_LIMIT if learned_only else 5):
                    break
            now = time.time()
            self.db.executemany("UPDATE edges SET hit_x=?,hit_r=?,hit_y=? WHERE id=?",
                                [(now, now, now, i) for i, _ in selected.values()])
            # Recorded tool results can contain entire documents; cases are previews.
            def excerpt(value):
                return value if len(value) <= 480 else value[:479] + "…"

            return [dict(input=excerpt(x), tool_result=excerpt(r), output=excerpt(y), similarity=score)
                    for (x, r, y), (_, score) in selected.items()]

    def _inputs(self, source, cfg):
        selected = sorted(i for i,d in self._neighbors(source, cfg) if d <= cfg["input_radius"])
        if not selected:
            return []
        where = "WHERE id IN (" + ",".join("?" for _ in selected) + ")"
        self.db.execute(f"UPDATE edges SET hit_x=? {where}", (time.time(), *selected))
        return self.db.execute(f"SELECT id,input,x FROM edges {where} ORDER BY id", selected).fetchall()

    def _complete(self, target, cfg):
        if target.texts[0] == "finish":
            return "finish", []
        inputs = self._inputs(target.center, cfg)
        texts = target.texts + [text for _, text, _ in inputs]
        vectors = np.vstack([target.vectors, *(np.frombuffer(x, dtype="float32") for _, _, x in inputs)])
        representative = texts[int((vectors @ unit_mean(vectors)).argmax())]
        return label(texts, representative), inputs

    def _choices(self, inputs, result, cfg):
        if not inputs:
            return []
        selected = [row[0] for row in inputs]
        placeholders = ", ".join("?" for _ in selected)
        where = f"WHERE id IN ({placeholders})"
        rows = self.db.execute(f"SELECT output,r,y,id,weight FROM edges {where} ORDER BY id", selected).fetchall()
        now = time.time()
        if result is None:
            self.db.execute(f"UPDATE edges SET hit_y=? {where}", (now, *selected))
        else:
            self.db.execute(f"UPDATE edges SET hit_y=?, hit_r=? {where}", (now, now, *selected))
        ys = np.stack([np.frombuffer(row[2],dtype="float32") for row in rows])
        rs = (np.stack([np.frombuffer(row[1], dtype="float32") for row in rows])
              if result is not None else None)
        choices = []
        # The reserved terminal action cannot merge with a nearby ordinary action.
        terminal = [i for i, row in enumerate(rows) if row[0] == "finish"]
        ordinary = [i for i, row in enumerate(rows) if row[0] != "finish"]
        groups = [terminal] if terminal else []
        if ordinary:
            groups.extend([ordinary[i] for i in cluster]
                          for cluster in output_clusters(ys[ordinary], cfg["output_radius"]))
        for members in sorted(groups, key=min):
            y = unit_mean(ys[members])
            weights = np.array([rows[i][4] for i in members])
            mass = float(weights.sum())
            if mass <= 0:
                continue
            if result is None:
                score = math.log(mass)
            else:
                edge = np.average(rs[members], axis=0, weights=weights)
                sim = float(result @ edge) / max(float(np.linalg.norm(edge)), 1e-12)
                if sim < cfg["min_result_similarity"]:
                    continue
                score = sim / cfg["temperature"] + math.log(mass / len(members))
            texts = [rows[i][0] for i in members]
            choices.append((score, Target(y, texts, ys[members], tuple(rows[i][3] for i in members))))
        if not choices:
            return []
        peak = max(v[0] for v in choices)
        normalizer = peak + math.log(sum(math.exp(v[0]-peak) for v in choices))
        return [(s-normalizer, target) for s, target in choices]

    def query(self, input_text, tool_result, cfg):
        self.expire(cfg)
        return list(dict.fromkeys(" → ".join(path) for path, _ in self._paths(input_text, tool_result, cfg)))

    def suggest(self, observations, cfg):
        """Snapshot the first-hop evidence for this request, isolated from concurrent queries."""
        self.expire(cfg)
        paths, heads = {}, {}
        for action, result in dict.fromkeys(observations):
            for path, head in self._paths(action, result, cfg):
                paths[" → ".join(path)] = None
                if head.ids not in heads:
                    heads[head.ids] = FirstHop(head.center, head.ids, np.clip(head.vectors @ head.center, 0, 1))
        return list(paths), tuple(heads.values())

    def _paths(self, input_text, tool_result, cfg):
        width,depth = cfg["width"],cfg["depth"]
        with self.lock:
            if self._index() is None:
                return []
        x,r = self.encode([input_text,tool_result])
        with self.lock, self.db:
            if self._index() is None:
                return []
            beam = [(0., self._inputs(x, cfg), (), None)]
            for hop in range(depth):
                candidates = []
                for score, inputs, path, first in beam:
                    choices = self._choices(inputs, r if hop == 0 else None, cfg)
                    if not choices and path:
                        candidates.append((score, None, path, first))
                    candidates.extend((score+s, target, path, first or target) for s, target in choices)
                beam = []
                for score, target, path, first in sorted(candidates, key=lambda a: -a[0])[:width]:
                    if target is None:
                        beam.append((score, [], path, first))
                    else:
                        name, inputs = self._complete(target, cfg)
                        beam.append((score, inputs, (*path, name), first))
                if not any(inputs for _, inputs, _, _ in beam):
                    break
            return [(path, first) for _, _, path, first in beam if path]

    def feedback(self, ticket, descriptions, cfg):
        texts = list(dict.fromkeys(t.strip() for t in descriptions if isinstance(t,str) and t.strip()))
        if not ticket or not texts or cfg["learning_rate"] == 0:
            return
        actual = np.asarray(self.encode(texts))
        evidence = {}
        for head in ticket:
            y = float(np.clip((actual @ head.center).max(), 0, 1))
            for i, s in zip(head.ids, head.similarities):
                evidence[i] = max((float(s), y), evidence.get(i, (0., 0.)))
        with self.lock, self.db:
            # Read and update the live value in SQL; outstanding requests may share samples.
            self.db.executemany("UPDATE edges SET weight=weight+?*(?-weight) WHERE id=?",
                                [(cfg["learning_rate"]*s, y, i) for i,(s,y) in evidence.items()])
            now = time.time()
            high = cfg["protect_weight"]
            self.db.executemany("""UPDATE edges SET
                hit_x=CASE WHEN protected=1 AND weight<? THEN ? ELSE hit_x END,
                protected=(weight>=?) WHERE id=?""", [(high, now, high, i) for i in evidence])
            if self.db.executemany("DELETE FROM edges WHERE id=? AND weight<?",
                                   [(i, cfg["delete_weight"]) for i in evidence]).rowcount:
                self.index = None
