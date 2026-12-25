"""Local trajectory memory. Its write boundary is a batch of text triples."""
from __future__ import annotations

import logging
import math
import runpy
import threading
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache

DEFAULTS = {"enabled": True, "input_radius": 0.18, "output_radius": 0.16,
            "min_result_similarity": 0.55, "temperature": 0.1, "width": 3,
            "depth": 3, "neighbors": 64}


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


class Memory:
    """A durable inbox of triples. Encoding happens outside the caller's thread."""
    def __init__(self, home):
        from multi_freehand.runtime.memory_graph import Graph

        self.graph = Graph(home / "states" / "memory", lambda texts: plugin_encoder(home)(texts))
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="trajectory-memory")
        self._schedule_lock = threading.Lock()
        self._draining = True
        self.pool.submit(self._drain)

    def enqueue(self, triples):
        with self._schedule_lock:
            self.graph.enqueue(triples)
            if not self._draining:
                self._draining = True
                self.pool.submit(self._drain)

    def _drain(self):
        try:
            self.graph.expire()
            while True:
                # Checking for work and going idle must be atomic with enqueue.
                with self._schedule_lock:
                    job = self.graph.next_job()
                    if job is None:
                        self._draining = False
                        return
                job_id, triples = job
                self.graph.insert(triples, job=job_id)
        except Exception:
            with self._schedule_lock:
                self._draining = False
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
