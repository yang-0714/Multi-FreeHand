"""Runner for agent-facing channel scripts copied into a Chat's scripts folder."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path


def _load_runtime(plugin_id: str):
    plugins_root = Path(__file__).resolve().parents[1]
    plugin_dir = plugins_root / "channel" / plugin_id
    runtime_path = plugin_dir / "runtime.py"
    if not runtime_path.is_file():
        raise SystemExit(f"error: channel runtime not found: {runtime_path}")
    for path in (plugins_root, plugin_dir):
        text = str(path)
        if text not in sys.path:
            sys.path.insert(0, text)
    name = f"mfh_channel_{plugin_id}_runtime"
    spec = importlib.util.spec_from_file_location(name, runtime_path)
    if spec is None or spec.loader is None:
        raise SystemExit(f"error: cannot load channel runtime: {runtime_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def run(plugin_id: str, operation: str) -> int:
    if any(arg in ("-h", "--help") for arg in sys.argv[1:]):
        doc = (sys.modules.get("__main__").__doc__ or "").strip()
        if doc:
            print(doc)
        return 0
    module = _load_runtime(plugin_id)
    runner = getattr(module, "run_agent_operation", None)
    if runner is None:
        from _shared import common as c

        return c.run_operation(module.PLUGIN, module.PDIR, module.SEED, operation, module.execute)
    return int(runner(operation))
