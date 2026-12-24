"""Shared helpers for Multi-FreeHand plugin CLIs (stdlib only)."""

from __future__ import annotations

import copy
import json
import os
import re
import signal
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable

ACCOUNT_RE = re.compile(r"^[a-zA-Z0-9_-]+$")

try:
    from . import platform_compat as fcntl
except ImportError:  # Standalone plugin scripts may import common directly.
    import platform_compat as fcntl

fcntl.configure_stdio()


def home() -> Path:
    return Path(os.environ.get("MULTI_FREEHAND_HOME") or (Path.cwd() / ".multi-freehand")).expanduser().resolve()


def now_ms() -> int:
    return int(time.time() * 1000)


def uid(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex}"


def need(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} is required")
    return value.strip()


def one_of(value: Any, values: list[str], label: str) -> str:
    if value not in values:
        raise ValueError(f"Invalid {label}: {value}")
    return value


def read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return copy.deepcopy(default)


def write_json(path: Path, value: Any) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".{uuid.uuid4().hex}.tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def plugin_state_dir(pdir: Path) -> Path:
    return home() / "states" / "plugins" / Path(pdir).resolve().name


def state_path(pdir: Path) -> Path:
    return plugin_state_dir(pdir) / "state.json"


def load_state(pdir: Path, seed: Any) -> Any:
    return read_json(state_path(pdir), seed)


@contextmanager
def state_lock(pdir: Path):
    """Serialize one plugin's load/execute/save transaction across processes."""
    path = state_path(pdir)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(".state.lock")
    with lock_path.open("a+") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def save_state(pdir: Path, state: Any) -> None:
    with state_lock(pdir):
        write_json(state_path(pdir), state)


def load_config(pdir: Path) -> dict[str, Any]:
    path = plugin_state_dir(pdir) / "config.json"
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        path = pdir / "config.schema.json"
        try:
            schema = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        if not isinstance(schema, dict):
            raise ValueError(f"{path} must contain a JSON object")
        value = schema.get("default", {})
    if not isinstance(value, dict):
        raise ValueError(f"Plugin configuration in {path} must be an object")
    return value


def find_agent(agent_id: str) -> dict[str, Any] | None:
    record = read_json(home() / "states" / agent_id / "record.json", None)
    return record if isinstance(record, dict) and record.get("id") else None


def current_agent() -> dict[str, Any] | None:
    raw = os.environ.get("MULTI_FREEHAND_AGENT") or ""
    if raw.startswith("agent:"):
        agent_id = raw[len("agent:"):]
        record = find_agent(agent_id)
        if record is not None:
            return {**record, "address": f"agent:{record['id']}"}
        if agent_id:
            return {"id": agent_id, "address": f"agent:{agent_id}"}
    return None


class Ctx:
    def __init__(self, plugin: str, pdir: Path, agent: dict[str, Any] | None = None) -> None:
        self.plugin = plugin
        self.plugin_dir = pdir
        self.home = home()
        self.agent = agent if agent is not None else current_agent()
        self.turn = os.environ.get("MULTI_FREEHAND_TURN")
        self.config = load_config(pdir)

    @property
    def agent_id(self) -> str:
        return str((self.agent or {}).get("id") or "unknown")

    @property
    def agent_kind(self) -> str:
        return str((self.agent or {}).get("kind") or "unknown")

    def with_agent(self, agent: dict[str, Any]) -> "Ctx":
        other = copy.copy(self)
        other.agent = agent
        return other


def read_agent_input(ctx: Ctx) -> tuple[Ctx, dict[str, Any]]:
    raw = sys.stdin.read().strip()
    data = json.loads(raw) if raw else {}
    if not isinstance(data, dict):
        data = {}
    if isinstance(data.get("agent"), dict) and data["agent"].get("id"):
        ctx = ctx.with_agent(data["agent"])
    return ctx, data


def help_text(plugin: str, operations: dict[str, str], extra: str = "") -> str:
    lines = [
        f"{plugin} plugin CLI",
        "",
        f"Usage: multi-freehand plugin {plugin} <operation> '<JSON arguments>'",
        f"       multi-freehand plugin {plugin} <operation> -    # read JSON arguments from stdin",
        "",
        "Arguments are one JSON object. Results print as JSON on stdout; errors print 'error: ...' to stderr and exit 1.",
        "",
        "Operations:",
    ]
    for op, description in operations.items():
        lines.append(f"  {op}: {description}")
    if extra:
        lines += ["", extra.strip()]
    return "\n".join(lines)


def print_help(plugin: str, operations: dict[str, str], extra: str = "") -> None:
    print(help_text(plugin, operations, extra))


def run_domain(
    plugin: str,
    pdir: Path,
    seed: Any,
    operations: dict[str, str],
    execute: Callable[[str, dict[str, Any], Any, Ctx], Any],
    system_fn: Callable[[Any, dict[str, Any], Ctx], str] | None = None,
    extra_help: str = "",
    *,
    persist: Callable[[Any], None] | None = None,
) -> int:
    argv = sys.argv[1:]
    if not argv or argv[0] in ("--help", "-h", "help"):
        print_help(plugin, operations, extra_help)
        return 0
    op = argv[0]
    ctx = Ctx(plugin, pdir)
    try:
        if op == "system":
            ctx, data = read_agent_input(ctx)
            with state_lock(pdir):
                state = load_state(pdir, seed)
                text = system_fn(state, data, ctx) if system_fn is not None else ""
            print(text or "")
            return 0
        if op not in operations:
            raise ValueError(f"unknown operation: {op}")
        args: dict[str, Any] = {}
        if len(argv) > 1:
            raw = sys.stdin.read() if argv[1] == "-" else argv[1]
            try:
                args = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise ValueError(f"arguments must be valid JSON: {exc}") from None
            if not isinstance(args, dict):
                raise ValueError("arguments must be a JSON object")
        # Hold the per-plugin lock across load, execute, and save.
        # This prevents concurrent CLI writers from losing each other's updates.
        with state_lock(pdir):
            state = load_state(pdir, seed)
            result = execute(op, args, state, ctx)
            if persist is None:
                write_json(state_path(pdir), state)
            else:
                persist(state)
        if isinstance(result, str):
            print(result)
        else:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:  # noqa: BLE001
        print(f"error: {exc}", file=sys.stderr)
        return 1


def run_operation(
    plugin: str,
    pdir: Path,
    seed: Any,
    op: str,
    execute: Callable[[str, dict[str, Any], Any, Ctx], Any],
    *,
    persist: Callable[[Any], None] | None = None,
) -> int:
    """Run one agent-facing channel script operation with the normal state transaction."""
    ctx = Ctx(plugin, pdir)
    argv = sys.argv[1:]
    try:
        args: dict[str, Any] = {}
        if len(argv) > 1:
            raise ValueError("expected one JSON object argument or '-'")
        if argv:
            raw = sys.stdin.read() if argv[0] == "-" else argv[0]
            try:
                args = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise ValueError(f"arguments must be valid JSON: {exc}") from None
            if not isinstance(args, dict):
                raise ValueError("arguments must be a JSON object")
        with state_lock(pdir):
            state = load_state(pdir, seed)
            result = execute(op, args, state, ctx)
            if persist is None:
                write_json(state_path(pdir), state)
            else:
                persist(state)
        if isinstance(result, str):
            print(result)
        else:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:  # noqa: BLE001
        print(f"error: {exc}", file=sys.stderr)
        return 1


def runtime_help_text(plugin: str, operations: dict[str, str]) -> str:
    lines = [f"{plugin} channel runtime", "", "Internal operations used by Multi-FreeHand:"]
    for op, description in operations.items():
        lines.append(f"  {op}: {description}")
    return "\n".join(lines)


def parse_stdin_json() -> dict[str, Any]:
    raw = sys.stdin.read().strip()
    if not raw:
        return {}
    value = json.loads(raw)
    return value if isinstance(value, dict) else {}


# ---- runtime bridge ---------------------------------------------------------------------------------------------- #
class HttpError(RuntimeError):
    def __init__(self, message: str, rejected: bool = False) -> None:
        super().__init__(message)
        self.rejected = rejected


def runtime_url() -> str:
    return os.environ.get("MULTI_FREEHAND_URL") or f"http://127.0.0.1:{os.environ.get('MULTI_FREEHAND_PORT', '4319')}"


def runtime_command(payload: dict[str, Any], *, timeout: float | None = None) -> Any:
    url = runtime_url().rstrip("/") + "/command"
    actor = os.environ.get("MULTI_FREEHAND_AGENT")
    body = {**({"actor": actor} if actor else {}), **payload}
    request = urllib.request.Request(
        url,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"content-type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=60 if timeout is None else max(0.001, float(timeout))) as response:
            return json.loads(response.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            detail = json.loads(raw).get("error") or raw
        except ValueError:
            detail = raw
        raise RuntimeError(detail) from None
    except urllib.error.URLError as exc:
        raise RuntimeError(f"cannot reach the multi-freehand server at {runtime_url()} ({exc.reason})") from None


def account_profile(label: str, name: Any) -> dict[str, Any]:
    text = name.strip() if isinstance(name, str) else ""
    if not text or "\n" in text or "\r" in text:
        raise ValueError("account display name is missing")
    return {"name": text, "title": f"{label}:{text}"}


def run_account_hook(
    plugin: str,
    pdir: Path,
    fetch: Callable[[str, dict[str, Any]], dict[str, Any]],
) -> int:
    try:
        data = parse_stdin_json()
        ctx = Ctx(plugin, pdir)
        account, config = account_of(plugin, data, ctx)
        result = fetch(account, config)
        if result is not None:
            print(json.dumps(result, ensure_ascii=False))
        return 0
    except Exception as exc:  # noqa: BLE001
        print(f"error: {exc}", file=sys.stderr)
        return 1


def ensure_chat_receive(
    channel: str,
    account: str,
    peer: str,
    message: dict[str, Any],
    *,
    delivery: str = "remind",
    description: str | None = None,
) -> dict[str, Any]:
    agents = runtime_command({"action": "agent_list"}).get("agents") or []
    chat = next(
        (
            item
            for item in agents
            if item.get("kind") == "chat" and item.get("channel") == channel and item.get("account") == account
        ),
        None,
    )
    if chat is None:
        chat = runtime_command(
            {
                "action": "agent_create",
                "kind": "chat",
                "channel": channel,
                "account": account,
            }
        ).get("agent")
    command: dict[str, Any] = {
        "action": "channel_receive",
        "channel": channel,
        "account": account,
        "peer": peer,
        "message": message,
        "delivery": delivery,
    }
    if isinstance(description, str) and description.strip():
        command["description"] = description.strip()
    return runtime_command(command)


# ---- HTTP -------------------------------------------------------------------------------------------------------- #
def http_json(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: Any = None,
    form: dict[str, Any] | None = None,
    timeout: float = 30.0,
) -> Any:
    request_headers = dict(headers or {})
    data: bytes | None = None
    if form is not None:
        data = urllib.parse.urlencode(form).encode("utf-8")
        request_headers.setdefault("content-type", "application/x-www-form-urlencoded")
    elif body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        request_headers.setdefault("content-type", "application/json")
    request = urllib.request.Request(url, data=data, headers=request_headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8", "replace")
            if response.status == 204 or not raw:
                return {}
            try:
                value = json.loads(raw)
            except ValueError:
                raise HttpError(f"HTTP {response.status} returned no JSON receipt", rejected=False) from None
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = {}
        message = parsed.get("msg") or parsed.get("message") or raw or f"HTTP {exc.code}"
        if isinstance(parsed, dict) and parsed.get("code") is not None:
            message = f"HTTP {exc.code}, code={parsed.get('code')}: {message}"
        raise HttpError(message, rejected=400 <= exc.code < 500) from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise HttpError(str(exc), rejected=False) from None
    if isinstance(value, dict) and value.get("code") not in (None, 0):
        raise HttpError(f"platform rejected request: {value.get('msg') or value.get('message') or value}", rejected=True)
    return value


# ---- channel helpers --------------------------------------------------------------------------------------------- #
def account_of(plugin: str, args: dict[str, Any], ctx: Ctx) -> tuple[str, dict[str, Any]]:
    account = args.get("account")
    if not account:
        agent = ctx.agent or {}
        if agent.get("channel") == plugin and agent.get("account"):
            account = agent.get("account")
        else:
            account = "default"
    if not isinstance(account, str) or not ACCOUNT_RE.fullmatch(account):
        raise ValueError("Invalid account identifier")
    accounts = ctx.config.get("accounts") if isinstance(ctx.config.get("accounts"), dict) else {}
    config = accounts.get(account)
    return account, config if isinstance(config, dict) else {}


def channel_credential_path(pdir: Path, account: str) -> Path:
    if not ACCOUNT_RE.fullmatch(account):
        raise ValueError("Invalid account identifier")
    return plugin_state_dir(pdir) / "accounts" / f"{account}.json"


def read_channel_credential(pdir: Path, account: str) -> dict[str, Any]:
    from _shared.storage import exchange
    return exchange(plugin_state_dir(pdir), "credential.read", {"account": account}) or {}


def write_channel_credential(pdir: Path, account: str, value: dict[str, Any]) -> None:
    from _shared.storage import exchange
    exchange(plugin_state_dir(pdir), "credential.write", {"account": account, "value": value})


def parse_channel_target(target: Any) -> dict[str, str | None]:
    text = str(target or "")
    rest = text[len("channel:"):] if text.startswith("channel:") else text
    parts = rest.split(":", 2)
    return {
        "channel": parts[0] if len(parts) > 0 and parts[0] else None,
        "account": parts[1] if len(parts) > 1 and parts[1] else None,
        "peer": parts[2] if len(parts) > 2 and parts[2] else None,
    }


def channel_target(value: dict[str, Any]) -> str:
    """Resolve the platform-native target from a message-tool record or direct CLI args."""
    target = str(value.get("target") or "")
    if target.startswith("channel:"):
        peer = value.get("peer") or parse_channel_target(target).get("peer")
        if isinstance(peer, str) and peer:
            return peer
    return target


def _message_id_text(value: Any) -> str | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value:
        return str(value)
    if isinstance(value, str) and value:
        return value
    return None


def extract_message_id(result: Any) -> str | None:
    if not isinstance(result, dict):
        return None
    for key in ("messageId", "message_id", "msg_key"):
        value = _message_id_text(result.get(key))
        if value:
            return value
    value = _message_id_text(result.get("id"))
    if value:
        return value
    for key in ("data", "result"):
        nested = result.get(key)
        if isinstance(nested, dict):
            found = extract_message_id(nested)
            if found:
                return found
    return None


def _receipt_fingerprint(args: dict[str, Any], operation: str) -> str:
    payload = {
        "operation": operation,
        "target": args.get("target"),
        "text": args.get("text"),
        "image": args.get("image"),
    }
    return json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)


def _contract_fields(receipt: dict[str, Any], *, operation: str) -> dict[str, Any]:
    receipt.setdefault("schemaVersion", 1)
    receipt.setdefault("operation", operation)
    sent = receipt.get("sent")
    unknown = sent == "unknown"
    receipt["unknownOutcome"] = unknown
    receipt["reviewRequired"] = unknown or bool(receipt.get("idempotencyConflict"))
    receipt["retryable"] = False
    return receipt


def send_receipt(
    plugin: str,
    account: str,
    args: dict[str, Any],
    state: dict[str, Any],
    send: Callable[[], Any],
    *,
    turn: str | None = None,
    operation: str = "send",
) -> dict[str, Any]:
    key = args.get("idempotencyKey")
    if key is not None and (not isinstance(key, str) or not key.strip()):
        raise ValueError("idempotencyKey must be a non-empty string")
    fingerprint = _receipt_fingerprint(args, operation)
    outbox = state.setdefault("outbox", [])
    if key:
        for previous in outbox:
            if not isinstance(previous, dict) or previous.get("idempotencyKey") != key:
                continue
            if previous.get("_fingerprint") != fingerprint:
                conflict = _contract_fields({
                    "account": account, "target": args.get("target"), "text": args.get("text"),
                    "turn": turn, "at": now_ms(), "sent": False,
                    "error": "idempotency key conflicts with a different request",
                    "idempotencyKey": key, "idempotencyConflict": True,
                }, operation=operation)
                return conflict
            if previous.get("sent") == "unknown":
                blocked = copy.deepcopy(previous)
                blocked.pop("_fingerprint", None)
                blocked["replayBlocked"] = True
                return _contract_fields(blocked, operation=operation)
            replay = copy.deepcopy(previous)
            replay.pop("_fingerprint", None)
            replay["replayed"] = True
            return _contract_fields(replay, operation=operation)
    receipt: dict[str, Any] = {
        "account": account, "target": args.get("target"), "text": args.get("text"),
        "turn": turn, "at": now_ms(), "sent": "unknown", "operation": operation,
        "idempotencyKey": key, "provenance": args.get("provenance") or {},
        "evidence": args.get("evidence") or [],
    }
    try:
        result = send()
        message_id = extract_message_id(result)
        receipt["sent"] = True if message_id else "unknown"
        receipt["messageId"] = message_id
        receipt["result"] = result
    except HttpError as exc:
        receipt["sent"] = False if exc.rejected else "unknown"
        receipt["error"] = str(exc)
        code = getattr(exc, "code", None)
        if isinstance(code, int) and not isinstance(code, bool):
            receipt["code"] = code
    except Exception as exc:  # noqa: BLE001
        receipt["sent"] = "unknown"
        receipt["error"] = str(exc)
    _contract_fields(receipt, operation=operation)
    receipt["_fingerprint"] = fingerprint
    outbox.append(receipt)
    receipt.pop("_fingerprint", None)
    outbox[-1]["_fingerprint"] = fingerprint
    return receipt


def content_fields(value: dict[str, Any], fields: tuple[str, ...]) -> list[str]:
    provided = [key for key in fields if value.get(key) is not None]
    if not provided:
        raise ValueError("message must contain at least one content field: " + ", ".join(fields))
    return provided


def aggregate_receipts(
    parts: list[dict[str, Any]],
    total: int,
    *,
    operation: str = "send",
    idempotency_key: str | None = None,
    provenance: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if len(parts) == 1 and total == 1:
        return _contract_fields(dict(parts[0]), operation=operation)
    base = dict(parts[0]) if parts else {"sent": "unknown"}
    ids = [message_id for part in parts if (message_id := extract_message_id(part))]
    statuses = [receipt_status(part)[0] for part in parts]
    if len(parts) == total and all(status == "ok" for status in statuses):
        base["sent"] = True
    elif any(status == "failed" for status in statuses):
        base["sent"] = False
    else:
        base["sent"] = "unknown"
    base["messageId"] = ids[-1] if ids else None
    base["messageIds"] = ids
    base["parts"] = parts
    failure = next((part for part in parts if receipt_status(part)[0] != "ok"), None)
    if base["sent"] is not True and failure is not None:
        if failure.get("error"):
            base["error"] = failure["error"]
        if failure.get("exit_code") is not None:
            base["exit_code"] = failure["exit_code"]
    if idempotency_key is not None:
        base["idempotencyKey"] = idempotency_key
    if provenance is not None:
        base["provenance"] = provenance
    return _contract_fields(base, operation=operation)


def receipt_status(result: Any) -> tuple[str, str | None, str | None, int | None]:
    """Convert a plugin send receipt into worker status/message_id/error/exit_code."""
    if not isinstance(result, dict):
        return "unknown", None, "send returned no receipt", None
    sent = result.get("sent")
    message_id = extract_message_id(result)
    error = result.get("error") if isinstance(result.get("error"), str) else None
    raw_exit = result.get("exit_code")
    exit_code = raw_exit if isinstance(raw_exit, int) and not isinstance(raw_exit, bool) else None
    if sent is True or (isinstance(sent, str) and sent.lower() == "true"):
        return "ok", message_id, None, exit_code
    if sent is False or (isinstance(sent, str) and sent.lower() == "false"):
        return "failed", message_id, error or "send was rejected", exit_code
    if isinstance(sent, str) and sent.lower() == "unknown":
        return "unknown", message_id, error or "send was not confirmed (sent=unknown)", exit_code
    if sent is None and message_id:
        return "ok", message_id, None, exit_code
    return "unknown", message_id, error or f"send was not confirmed (sent={sent!r})", exit_code


def receive_raw_event(
    plugin: str,
    account: str,
    event_id: str,
    peer: str,
    raw: Any,
    state: dict[str, Any],
    *,
    sender: Any = None,
    scope: Any = None,
    delivery: str = "remind",
    description: str | None = None,
) -> dict[str, Any]:
    """Deliver the inbound raw payload unchanged to the bound Chat; metadata is only for routing/dedupe."""
    if not event_id or not peer:
        raise ValueError("event id and peer are required")
    inbox = state.setdefault("inbox", [])
    if any(item.get("account") == account and item.get("id") == event_id for item in inbox):
        return {"duplicate": True, "id": event_id}
    body = raw if isinstance(raw, dict) else {"raw": raw}
    extra = {"description": description} if isinstance(description, str) and description.strip() else {}
    job = ensure_chat_receive(plugin, account, str(peer), body, delivery=delivery, **extra)
    inbox.append(
        {
            "id": event_id,
            "account": account,
            "target": str(peer),
            "sender": sender,
            "scope": scope,
            "turn": job.get("id") if isinstance(job, dict) else None,
            "at": now_ms(),
        }
    )
    state.setdefault("conversations", {})[f"{account}:{peer}"] = {
        "account": account,
        "target": str(peer),
        "sender": sender,
        "scope": scope,
        "lastAt": now_ms(),
    }
    return job


def channel_system(cli: str) -> str:
    text = cli.strip()
    return f"CLI: {text}" if text else ""


# ---- channel worker ----------------------------------------------------------------------------------------------- #
# Bound result delivery so an unknown runtime outcome cannot cause an unbounded
# sender loop or let the worker claim another job.
_WORKER_RETRY_MAX_ATTEMPTS = 8
_WORKER_RETRY_DEADLINE_S = 12.0
_WORKER_RETRY_INITIAL_DELAY_S = 0.2


def run_channel_worker(
    plugin: str,
    account: str,
    receive: Callable[[], None] | None = None,
    send: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    poll_interval: float = 0.2,
) -> int:
    stop = threading.Event()

    def on_term(signum: int, frame: Any) -> None:
        stop.set()

    try:
        signal.signal(signal.SIGTERM, on_term)
        signal.signal(signal.SIGINT, on_term)
    except ValueError:
        pass

    def post(payload: dict[str, Any], *, retry: bool) -> dict[str, Any] | None:
        delay = _WORKER_RETRY_INITIAL_DELAY_S
        attempts = 0
        deadline = time.monotonic() + _WORKER_RETRY_DEADLINE_S if retry else None
        while not stop.is_set():
            attempts += 1
            try:
                remaining = None if deadline is None else max(0.001, deadline - time.monotonic())
                result = runtime_command(payload, timeout=remaining)
                return result if isinstance(result, dict) else {}
            except Exception as exc:  # noqa: BLE001
                print(f"{plugin} worker: {exc}", file=sys.stderr, flush=True)
                if not retry or attempts >= _WORKER_RETRY_MAX_ATTEMPTS:
                    return None
                remaining = deadline - time.monotonic() if deadline is not None else 0
                if remaining <= 0:
                    return None
                if stop.wait(min(delay, remaining)):
                    return None
                delay = min(delay * 2, 2.0)
        return None

    def sender() -> None:
        while not stop.is_set():
            response = post(
                {"action": "channel_take_ready", "channel": plugin, "account": account},
                retry=False,
            )
            if response is None:
                stop.wait(0.5)
                continue
            job = response.get("job")
            if not isinstance(job, dict):
                stop.wait(poll_interval)
                continue
            status = "unknown"
            message_id: str | None = None
            error: str | None = None
            exit_code: int | None = None
            if send is None:
                error = "plugin has no send implementation"
            else:
                try:
                    receipt = send(job)
                    status, message_id, error, exit_code = receipt_status(receipt)
                except ValueError as exc:
                    status = "failed"
                    error = str(exc)
                    print(f"{plugin} worker send rejected: {error}", file=sys.stderr, flush=True)
                except Exception as exc:  # noqa: BLE001
                    status = "unknown"
                    error = f"{exc.__class__.__name__}: {exc}"
                    print(f"{plugin} worker send error: {error}", file=sys.stderr, flush=True)
            payload: dict[str, Any] = {
                "action": "channel_send_result",
                "job_id": job.get("id"),
                "status": status,
            }
            if message_id:
                payload["message_id"] = message_id
            if error:
                payload["error"] = error
            if exit_code is not None:
                payload["exit_code"] = exit_code
            # An unconfirmed result must halt the sender before claiming another job.
            if post(payload, retry=True) is None:
                stop.set()
                break

    thread = None
    if send is not None:
        thread = threading.Thread(
            target=sender,
            name=f"{plugin}-worker-send-{account}",
            daemon=True,
        )
        thread.start()
    code = 0
    try:
        if receive is not None:
            receive()
        else:
            while not stop.wait(0.5):
                pass
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 0
    except KeyboardInterrupt:
        code = 130
    except Exception as exc:  # noqa: BLE001
        print(
            f"{plugin} worker receive error: {exc.__class__.__name__}: {exc}",
            file=sys.stderr,
            flush=True,
        )
        code = 1
    finally:
        stop.set()
        if thread is not None:
            thread.join(timeout=1.0)
    return code


def worker_entry(
    plugin: str,
    pdir: Path,
    receive: Callable[[str, dict[str, Any]], Any] | None,
    send: Callable[[str, dict[str, Any], dict[str, Any]], dict[str, Any]],
    *,
    receive_enabled: Callable[[dict[str, Any]], bool] | None = None,
) -> int:
    raw = sys.argv[2] if len(sys.argv) > 2 else ""
    try:
        data = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError as exc:
        print(f"error: worker arguments must be valid JSON: {exc}", file=sys.stderr)
        return 1
    if not isinstance(data, dict):
        print("error: worker arguments must be a JSON object", file=sys.stderr)
        return 1
    account = data.get("account")
    if account is None:
        account = "default"
    if not isinstance(account, str) or not ACCOUNT_RE.fullmatch(account):
        print("error: Invalid account identifier", file=sys.stderr)
        return 1
    ctx = Ctx(plugin, pdir)
    accounts = ctx.config.get("accounts") if isinstance(ctx.config.get("accounts"), dict) else {}
    config = accounts.get(account) if isinstance(accounts.get(account), dict) else {}
    enabled = config.get("listen") is not False
    if receive_enabled is not None:
        enabled = enabled and bool(receive_enabled(config))
    return run_channel_worker(
        plugin,
        account,
        receive=(lambda: receive(account, config)) if (receive is not None and enabled) else None,
        send=(lambda job: send(account, config, job)),
    )


def channel_seed() -> dict[str, Any]:
    return {"version": 1, "inbox": [], "outbox": [], "conversations": {}, "cursors": {}}
