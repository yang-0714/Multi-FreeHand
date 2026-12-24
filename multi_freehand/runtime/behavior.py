"""In-process step-scoped behavior expectations.

The runtime does not implement any matching algorithm itself. Python files in
``agents/shared/behavior/`` bind exactly one behavior function with
``@behavior.bind``. Before a model step the runtime calls that function with
the step's net-new ``{type, description}`` inputs, injects any expected
behavior items as a harness note, removes the note right after the call, and
records the step's outcome in the call trace.

Behavior code runs in-process and is loaded once, or again when the Agent
explicitly runs ``multi-freehand behavior reload``. It must be local and
deterministic: it must not call an external model or the network, though a
small local CPU model is fine if it is fast and cached.
"""
from __future__ import annotations

import importlib.util
import sys
import threading
import types
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Callable

try:
    from .config import shared_behavior_dir
except ImportError:  # agent.py run as a script
    from config import shared_behavior_dir

DEFAULTS: dict[str, Any] = {"enabled": False}

_ALREADY_BOUND = "behavior is already bound; only one behavior function can be bound"


def settings(config: dict[str, Any] | None) -> dict[str, Any]:
    """Resolved behavior settings from a config mapping (boolean or mapping)."""
    data = config if isinstance(config, dict) else {}
    raw = data.get("behavior_features")
    result = dict(DEFAULTS)
    if isinstance(raw, bool):
        result["enabled"] = raw
    elif isinstance(raw, dict):
        result["enabled"] = bool(raw.get("enabled", False))
    return result


def _relative(home: Path, path: Path) -> str:
    try:
        return str(path.resolve().relative_to(home.resolve()))
    except ValueError:
        return str(path)


class _Collector:
    def __init__(self, home: Path) -> None:
        self.home = home
        self.fn: Callable[..., Any] | None = None
        self.file: Path | None = None
        self.current: Path | None = None

    def bind(self, fn: Callable[..., Any]) -> Callable[..., Any]:
        if not callable(fn):
            raise TypeError("behavior.bind expects a callable")
        if self.fn is not None:
            raise RuntimeError(_ALREADY_BOUND)
        self.fn = fn
        self.file = self.current
        return fn


_load_context: ContextVar[_Collector | None] = ContextVar(
    "multi_freehand_behavior_load", default=None
)


def bind(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Bind the single behavior function; use as ``@behavior.bind`` in a behavior module."""
    collector = _load_context.get()
    if collector is None:
        raise RuntimeError("behavior.bind can only be called while a behavior module is loading")
    return collector.bind(fn)


class _State:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.loaded = False
        self.fn: Callable[..., Any] | None = None
        self.file = ""
        self.function = ""
        self.error: str | None = None


_states: dict[str, _State] = {}
_states_lock = threading.Lock()
_load_lock = threading.Lock()
_generation = 0
_generation_lock = threading.Lock()


def _state_for(home: Path) -> _State:
    key = str(Path(home).expanduser().resolve())
    with _states_lock:
        state = _states.get(key)
        if state is None:
            state = _State()
            _states[key] = state
        return state


def _within(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except (OSError, ValueError):
        return False


def _module_file(module: Any) -> Path | None:
    filename = getattr(module, "__file__", None)
    return Path(filename) if isinstance(filename, str) and filename else None


def _snapshot_modules(directory: Path) -> dict[str, Any]:
    removed: dict[str, Any] = {}
    for name, module in list(sys.modules.items()):
        path = _module_file(module)
        if path is not None and _within(path, directory):
            removed[name] = sys.modules.pop(name, module)
    return removed


def _restore_modules(directory: Path, snapshot: dict[str, Any]) -> None:
    for name, module in list(sys.modules.items()):
        path = _module_file(module)
        if path is not None and _within(path, directory):
            sys.modules.pop(name, None)
    sys.modules.update(snapshot)


def _loaded_from(path: Path) -> bool:
    target = path.resolve()
    for module in list(sys.modules.values()):
        filename = _module_file(module)
        if filename is None:
            continue
        try:
            if filename.resolve() == target:
                return True
        except OSError:
            continue
    return False


def _next_generation() -> int:
    global _generation
    with _generation_lock:
        _generation += 1
        return _generation


def _import_files(home: Path, directory: Path, collector: _Collector) -> None:
    files = sorted(path for path in directory.glob("*.py") if path.is_file())
    if not files:
        raise RuntimeError(
            f"no behavior module found in {_relative(home, directory)} (expected *.py)"
        )
    generation = _next_generation()
    directory_text = str(directory)
    inserted = directory_text not in sys.path
    if inserted:
        sys.path.insert(0, directory_text)
    try:
        for path in files:
            if _loaded_from(path):
                continue
            collector.current = path
            module_name = f"_multi_freehand_behavior_{generation}_{path.stem}"
            try:
                source = importlib.util.decode_source(path.read_bytes())
                code = compile(source, str(path), "exec")
                module = types.ModuleType(module_name)
                module.__file__ = str(path)
                module.__package__ = ""
                sys.modules[module_name] = module
                exec(code, module.__dict__)
            except (Exception, SystemExit) as exc:
                sys.modules.pop(module_name, None)
                if isinstance(exc, RuntimeError) and str(exc) == _ALREADY_BOUND:
                    raise RuntimeError(f"{_relative(home, path)}: {exc}") from exc
                raise RuntimeError(
                    f"{_relative(home, path)}: {exc.__class__.__name__}: {exc}"
                ) from exc
    finally:
        collector.current = None
        if inserted:
            try:
                sys.path.remove(directory_text)
            except ValueError:
                pass


def _load_locked(home: Path, state: _State) -> dict[str, Any]:
    directory = shared_behavior_dir(home)
    collector = _Collector(home)
    snapshot = _snapshot_modules(directory)
    token = _load_context.set(collector)
    try:
        _import_files(home, directory, collector)
        if collector.fn is None:
            raise RuntimeError(
                f"no behavior function bound in {_relative(home, directory)}; "
                "use @behavior.bind in one module"
            )
    except (Exception, SystemExit) as exc:
        _restore_modules(directory, snapshot)
        state.loaded = True
        state.error = str(exc).strip() or exc.__class__.__name__
        return {"ok": False, "error": state.error}
    except BaseException:
        _restore_modules(directory, snapshot)
        raise
    finally:
        _load_context.reset(token)
    file = _relative(home, collector.file) if collector.file is not None else ""
    state.fn = collector.fn
    state.file = file
    state.function = getattr(collector.fn, "__name__", "") or type(collector.fn).__name__
    state.loaded = True
    state.error = None
    return {"ok": True, "file": state.file, "function": state.function}


def ensure_loaded(home: Path) -> _State:
    """Load behavior modules once for this home; later edits require `reload`."""
    state = _state_for(Path(home))
    with state.lock:
        if not state.loaded:
            with _load_lock:
                if not state.loaded:
                    _load_locked(Path(home), state)
        return state


def reload(home: Path) -> dict[str, Any]:
    """Load behavior modules again and atomically replace the current binding.

    A failed reload keeps the previously bound function.
    """
    state = _state_for(Path(home))
    with state.lock, _load_lock:
        return _load_locked(Path(home), state)


def _parse_outputs(raw: Any) -> tuple[list[dict[str, str]] | None, str | None]:
    if not isinstance(raw, list):
        return None, "expect_behavior must return a list"
    outputs: list[dict[str, str]] = []
    for item in raw:
        if not isinstance(item, dict):
            return None, "expect_behavior output items must be objects with 'type' and 'description'"
        kind = item.get("type")
        description = item.get("description")
        if not isinstance(kind, str) or not kind.strip():
            return None, "expect_behavior output item 'type' must be a non-empty string"
        kind = kind.strip()
        if kind == "input":
            return None, "expect_behavior output 'type' cannot be 'input'"
        if not isinstance(description, str):
            return None, "expect_behavior output item 'description' must be a string"
        description = description.strip()
        if description:
            outputs.append({"type": kind, "description": description})
    return outputs, None


def expect_behavior(
    home: Path, config: dict[str, Any] | None, inputs: list[dict[str, str]],
) -> tuple[list[dict[str, str]] | None, str | None]:
    """Call the bound behavior function; return (expected behavior items or None, error or None)."""
    opts = settings(config)
    if not opts["enabled"]:
        return None, None
    state = ensure_loaded(Path(home))
    with state.lock:
        fn = state.fn
        load_error = state.error
    if fn is None:
        return None, load_error or "no behavior function bound"
    copied = [
        {"type": str(item["type"]), "description": str(item["description"])}
        for item in inputs
        if isinstance(item, dict) and "type" in item and "description" in item
    ]
    try:
        raw = fn(copied)
    except (Exception, SystemExit) as exc:
        return None, f"expect_behavior failed: {exc.__class__.__name__}: {exc}"
    return _parse_outputs(raw)
