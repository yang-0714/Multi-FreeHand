"""工作台侧的实例选择；每个请求始终使用开始时选定的目标。"""
import hashlib
import json
import threading
import uuid
from functools import lru_cache

from . import plugin_registry as registry, plugin_settings


class Selection:
    def __init__(self, home):
        self.home = home
        self.lock = threading.RLock()
        self.signature = None
        self.changed = False

    def snapshot(self):
        with self.lock:
            active = [(p, plugin_settings.read(self.home, p)) for p in registry.list_plugins(self.home)
                      if p['kind'] == 'backend' and p['enabled']]
            signature = json.dumps([(p['id'], c) for p, c in active], sort_keys=True)
            if signature != self.signature:
                self.changed = self.signature is not None
                self.signature = signature
                self.scope = hashlib.sha256((str(self.home) + signature).encode()).hexdigest()
                self.target = uuid.uuid4().hex
            return self.target, active

    def inventory(self):
        with self.lock:
            target, active = self.snapshot()
            items = registry.plugin_inventory(self.home, kind='backend')
            return dict(target=target, active=active[0][0]['id'] if len(active) == 1 else None,
                        conflict=len(active) > 1, plugins=items)


@lru_cache(maxsize=16)
def transport(path, mtime):
    namespace = {'__file__': str(path), '__name__': 'backend_transport'}
    exec(compile(path.read_bytes(), str(path), 'exec'), namespace)
    return namespace['request']


def forward(plugin, config, method, path, body):
    root = plugin['path'].resolve()
    module = (root / plugin['backend']).resolve()
    module.relative_to(root)
    return transport(module, module.stat().st_mtime_ns)(config, method, path, body)
