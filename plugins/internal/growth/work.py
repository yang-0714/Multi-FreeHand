"""Verify a specific section of a bound first model request."""
from __future__ import annotations

import ending
import shared_read


def section_proof(base, start, deliveries, section, *, selected=None):
    try:
        journal = base/'session/log/journal.jsonl'
        trace = base/'trace'
        cap = 64 * 1024 * 1024
        if any(p.resolve()!=p for p in (journal,trace)) or any(
                p.resolve()!=p or not p.is_file() or p.stat().st_size>cap
                for p in (trace/'requests.jsonl',trace/'blobs.jsonl')):
            return None
        proof = shared_read.first_prefix(list(ending.tail(journal,ending.LIMIT)),trace,start,deliveries)
        if not proof or proof[1].rstrip('\n').split('\n\n').count(section)!=1:
            return None
        if selected is not None and not shared_read.practice_marker(proof[1],selected):
            return None
        return proof[0]
    except (OSError,ValueError,TypeError,RuntimeError,RecursionError):
        return None
    return None
