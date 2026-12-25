"""Local behavior memory. Its write boundary is a batch of text triples."""
from __future__ import annotations

import logging
import math
import runpy
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache

DEFAULTS = {"enabled": True, "input_radius": 0.18, "output_radius": 0.16,
            "min_result_similarity": 0.55, "temperature": 0.1, "width": 3,
            "depth": 3, "neighbors": 64, "ttl_days": 30,
            "initial_weight": 0.5, "learning_rate": 0.1, "delete_weight": 0.1,
            "protect_weight": 0.9, "ttl_min_factor": 0.25, "ttl_max_factor": 1.75}


def settings(options=None):
    if options is None:
        options = {}
    if not isinstance(options, dict) or options.keys() - DEFAULTS.keys():
        raise ValueError("unknown or invalid memory settings")
    cfg = {**DEFAULTS, **options}
    if type(cfg["enabled"]) is not bool:
        raise ValueError("memory.enabled must be boolean")
    for key in ("width", "depth", "neighbors", "ttl_days"):
        if type(cfg[key]) is not int or cfg[key] < 1:
            raise ValueError(f"memory.{key} must be a positive integer")
    for key, low, high in (("input_radius", 0, 2), ("output_radius", 0, 2),
                           ("min_result_similarity", -1, 1), ("temperature", 0, math.inf),
                           ("initial_weight", 0, 1), ("learning_rate", 0, 1),
                           ("delete_weight", 0, 1), ("protect_weight", 0, 1),
                           ("ttl_min_factor", 0, math.inf), ("ttl_max_factor", 0, math.inf)):
        value = cfg[key]
        if type(value) not in (int, float) or not math.isfinite(value) or not low <= value <= high:
            raise ValueError(f"invalid memory.{key}")
    if cfg["temperature"] == 0:
        raise ValueError("memory.temperature must be positive")
    if not cfg["delete_weight"] < cfg["protect_weight"] or cfg["initial_weight"] < cfg["delete_weight"]:
        raise ValueError("delete_weight must be below protect_weight and no greater than initial_weight")
    if not 0 < cfg["ttl_min_factor"] <= cfg["ttl_max_factor"]:
        raise ValueError("TTL factors must be positive and ordered from minimum to maximum")
    return cfg


def instance_settings(home):
    from .config import read_config
    return settings(read_config(home).get("memory"))


def expiry_cutoff(cfg, now=None):
    return (time.time() if now is None else now) - cfg["ttl_days"] * 86400


class Memory:
    """A durable inbox of triples. Encoding happens outside the caller's thread."""
    def __init__(self, home):
        from multi_freehand.runtime.memory_graph import Graph

        self.home = home
        self.graph = Graph(home / "states" / "memory", lambda texts: plugin_encoder(home)(texts))
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="behavior-memory")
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
            while True:
                # Checking for work and going idle must be atomic with enqueue.
                with self._schedule_lock:
                    job = self.graph.next_job()
                    if job is None:
                        self._draining = False
                        return
                job_id, triples = job
                self.graph.insert(triples, job=job_id, cfg=instance_settings(self.home))
        except Exception:
            with self._schedule_lock:
                self._draining = False
            logging.getLogger(__name__).exception("behavior memory write failed; request remains queued")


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
