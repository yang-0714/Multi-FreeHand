"""按浏览器持有的窗口版本返回变化；只保留有限数量的行摘要。"""

import hashlib
import json
import threading
import uuid
from collections import OrderedDict


_lock = threading.Lock()
_versions = OrderedDict()
_max_rows = 16000


def _tables(kind, payload):
    if kind == "/api/snapshot":
        return payload["snapshot"]["state"]
    return {"lines": dict.fromkeys(payload["lines"]),
            "steps": {step["id"]: step for steps in payload["lines"].values() for step in steps}}


def response(home, kind, payload, since):
    tables = _tables(kind, payload)
    if sum(map(len, tables.values())) > _max_rows:
        return payload
    hashes = {name: {k: hashlib.blake2b(json.dumps(v, ensure_ascii=False, separators=(",", ":")).encode(),
                                        digest_size=16).digest() for k, v in rows.items()}
              for name, rows in tables.items()}
    version = uuid.uuid4().hex
    scope = (str(home), kind)
    with _lock:
        old = _versions.get((*scope, since))
        _versions[(*scope, version)] = hashes
        while len(_versions) > 16:
            _versions.popitem(last=False)
    if old is None:
        return {**payload, "version": version}
    delta = {}
    for name, rows in tables.items():
        before = old.get(name, {})
        puts = {k: v for k, v in rows.items() if before.get(k) != hashes[name][k]}
        drops = list(before.keys() - rows.keys())
        if puts or drops:
            delta[name] = {"put": puts, "drop": drops}
    meta = ({k: v for k, v in payload["snapshot"].items() if k != "state"}
            if kind == "/api/snapshot" else {"errors": payload["errors"]})
    return {"generatedAt": payload["generatedAt"], "version": version, "base": since,
            "delta": delta, "meta": meta}
