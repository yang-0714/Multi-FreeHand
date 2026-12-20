"""Address-based routing: Chat binding, Chat-only Task creation, and message delivery."""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import sqlite3
import tempfile
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from functools import wraps
from typing import Any, Callable

from . import budget, config as cfg, local_channel, messages, plugin_registry, plugins, prompts, retention
from .mailbox import MailboxRuntime
from .worker import Worker, default_agent_factory

CHANNEL_SEND_EXECUTION_CAP = 120.0
RUNTIME_CLOCK_INTERVAL_S = 1.0
BUDGET_WAKE_SOURCE = "plugin:router"
DEFAULT_BUDGET_STATE = {
    "lastPollAt": 0,
    "lastSentAt": 0,
    "lastNoticeKind": None,
    "lastTarget": None,
    "balanceYuan": None,
    "capYuan": None,
    "spentTodayYuan": 0.0,
    "today": None,
    "lastTotalCostYuan": None,
    "lastCostKnown": None,
    "lastTickAt": 0,
    "sentCount": 0,
    "lastWakeAt": {},
}


def _serialized(method):
    """让 Agent 创建、投递和回收在同一把 Router 锁下检查归属。"""
    @wraps(method)
    def call(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)
    return call


def _budget_day(now_ms: int) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(now_ms / 1000.0))


def _last_event_ts_ms(path: Path) -> int | None:
    try:
        size = path.stat().st_size
        with open(path, "rb") as handle:
            if size > 65536:
                handle.seek(size - 65536)
            raw = handle.read().decode("utf-8", errors="replace")
    except OSError:
        return None
    for line in reversed(raw.splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        ts = event.get("ts") if isinstance(event, dict) else None
        if isinstance(ts, (int, float)) and not isinstance(ts, bool):
            return int(ts * 1000) if ts < 1e12 else int(ts)
    return None


def _budget_wake_priority(agent: dict[str, Any], last_wake_at: dict[str, float]) -> tuple[float, float, str]:
    address = str(agent["address"])
    raw_created = agent.get("created_at")
    created = (
        float(raw_created)
        if isinstance(raw_created, (int, float)) and not isinstance(raw_created, bool)
        else 0.0
    )
    return (float(last_wake_at.get(address, 0.0)), created, address)


def _last_budget_wake_stalled(path: Path, prompt: str, *, limit: int = 256 * 1024) -> bool:
    """Whether the latest completed budget wake repeated *prompt* without a tool result.

    A custom wake is a work hint, not a timer obligation. If the same hint has produced
    multiple consecutive normal text-only turns, repeatedly enqueueing it only burns turns
    and can starve other chats. A later user delivery, a changed prompt, or any tool result
    clears this condition. One text-only turn is allowed so a model can resume a multi-step
    task on the next wake.
    The bounded read is deliberately conservative: missing or malformed history returns False.
    """
    try:
        resolved = path.resolve()
        if resolved != path or not path.is_file():
            return False
        with path.open("rb") as handle:
            size = handle.seek(0, 2)
            offset = max(0, size - limit)
            handle.seek(max(0, offset - 1))
            raw = handle.read(size - max(0, offset - 1))
        if offset:
            raw = raw.partition(b"\n")[2]
        rows = []
        for line in raw.splitlines():
            try:
                value = json.loads(line)
            except (ValueError, TypeError):
                continue
            if isinstance(value, dict):
                rows.append(value)
    except (OSError, RuntimeError):
        return False

    active: dict[str, Any] | None = None
    tool_results = 0
    consecutive_stalled = 0
    for row in rows:
        kind = row.get("kind")
        if kind == "turn_start":
            active = row
            tool_results = 0
            continue
        if active is None:
            continue
        if kind == "tool_end":
            tool_results += 1
            continue
        if kind != "turn_end" or row.get("turn") != active.get("turn"):
            continue
        inputs = active.get("inputs")
        match = (
            row.get("status") in ("done", "replied")
            and tool_results == 0
            and isinstance(inputs, list)
            and len(inputs) == 1
            and isinstance(inputs[0], dict)
            and inputs[0].get("source") == BUDGET_WAKE_SOURCE
            and inputs[0].get("description") == "budget high wake"
            and isinstance(inputs[0].get("message"), dict)
            and inputs[0]["message"].get("text") == prompt
        )
        active = None
        consecutive_stalled = consecutive_stalled + 1 if match else 0
    return consecutive_stalled >= 2


class ModelUsageTracker:
    """Incrementally sums journal `model_call` costs across every agent session.

    Journals are append-only per agent session and costs come only from actual model calls, so each
    call is counted exactly once even when a Task's transcript is seeded from a Chat snapshot.
    """

    def __init__(self, home: Path) -> None:
        self.home = Path(home)
        self._lock = threading.Lock()
        self._initialized = False
        self._today = ""
        self._offsets: dict[Path, int] = {}
        self._partial: dict[Path, bytes] = {}
        self._total_usd = 0.0
        self._today_usd = 0.0
        self._unknown_days: set[str] = set()
        self._undated_unknown = False
        self._archives: set[Path] = set()
        self._archived_days: dict[str, float] = {}
        self._archived_unknown_days: set[str] = set()
        self._archived_unknown_all = False

    def _paths(self) -> list[Path]:
        agents = self.home / "states"
        if not agents.is_dir():
            return []
        return [
            *agents.glob("*/session/log/journal.jsonl"),
        ]

    def _consume(self, raw: bytes, today: str) -> None:
        if not raw.strip():
            return
        try:
            record = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return
        if not isinstance(record, dict) or record.get("kind") != "model_call":
            return
        cost = record.get("cost_usd")
        ts = record.get("ts")
        has_ts = isinstance(ts, (int, float)) and not isinstance(ts, bool) and math.isfinite(float(ts))
        if isinstance(cost, bool) or not isinstance(cost, (int, float)) or not math.isfinite(float(cost)):
            if has_ts:
                self._unknown_days.add(_budget_day(int(float(ts) * 1000)))
            else:
                self._undated_unknown = True
            return
        value = float(cost)
        self._total_usd += value
        if has_ts and _budget_day(int(float(ts) * 1000)) == today:
            self._today_usd += value

    def _scan(self, paths: list[Path], today: str) -> None:
        for path in paths:
            try:
                size = path.stat().st_size
            except OSError:
                continue
            offset = self._offsets.get(path, 0)
            if size < offset:
                self._offsets.clear()
                self._partial.clear()
                self._total_usd = 0.0
                self._today_usd = 0.0
                self._unknown_days.clear()
                self._undated_unknown = False
                self._scan(paths, today)
                return
            if size == offset:
                continue
            try:
                with path.open("rb") as handle:
                    handle.seek(offset)
                    chunk = handle.read(size - offset)
            except OSError:
                continue
            self._offsets[path] = offset + len(chunk)
            data = self._partial.get(path, b"") + chunk
            lines = data.split(b"\n")
            self._partial[path] = lines.pop()
            for raw in lines:
                self._consume(raw, today)

    def refresh(self, now_ms: int) -> tuple[float, float, bool]:
        today = _budget_day(now_ms)
        with self._lock:
            paths = self._paths()
            archives = set((self.home / "states").glob("*/merged/*/record.json"))
            if archives != self._archives:
                self._archives = archives
                self._initialized = False
                self._archived_days.clear()
                self._archived_unknown_days.clear()
                self._archived_unknown_all = False
                for path in archives:
                    usage = cfg.read_json(path, {}).get("model_usage", {})
                    if not isinstance(usage, dict):
                        continue
                    for day, amount in (usage.get("days") or {}).items():
                        self._archived_days[day] = self._archived_days.get(day, 0) + amount
                    if "unknown_days" in usage or "unknown_undated" in usage:
                        self._archived_unknown_days.update(usage.get("unknown_days") or [])
                        if usage.get("unknown_undated"):
                            self._archived_unknown_all = True
                    elif usage.get("known", True) is False:
                        # 旧归档没有按天记录未知费用，只能保守地视为每天都不完整。
                        self._archived_unknown_all = True
            if not self._initialized:
                self._initialized = True
                self._today = today
                self._offsets.clear()
                self._partial.clear()
                self._total_usd = 0.0
                self._today_usd = 0.0
                self._unknown_days.clear()
                self._undated_unknown = False
            elif today != self._today:
                self._today = today
                self._today_usd = 0.0
            self._scan(paths, today)
            today_known = (
                not self._undated_unknown
                and not self._archived_unknown_all
                and today not in self._unknown_days
                and today not in self._archived_unknown_days
            )
            return (round(self._total_usd + sum(self._archived_days.values()), 6),
                    round(self._today_usd + self._archived_days.get(today, 0), 6),
                    today_known)


def _skill_name(text: str | None) -> str | None:
    if not isinstance(text, str):
        return None
    match = re.search(r"^\s*name:\s*(.+?)\s*$", text, re.M)
    return match.group(1).strip().strip("\"'") if match else None


def _validate_channel_message(message: Any) -> dict[str, Any]:
    if not isinstance(message, dict) or not message:
        raise ValueError("channel message must be a non-empty map (key-value object)")
    if "command" in message:
        raise ValueError(
            'channel message must be a structured map, not a "command" string; '
            'for example {"text": "..."}'
        )
    return message


class Router:
    def __init__(
        self,
        home: Path | str,
        url: str | None = None,
        agent_factory: Callable[[Path, str], Any] | None = None,
    ) -> None:
        self.home = Path(home)
        self.url = url
        self.agent_factory = agent_factory or default_agent_factory
        self._workers: dict[str, Worker] = {}
        self._lock = threading.RLock()
        self._closed = False
        self._budget_lock = threading.Lock()
        self._usage_tracker = ModelUsageTracker(self.home)
        # Router 邮箱：活跃投递与延时队列；pending requests 统一跟踪 agent/channel 的超时与 expect。
        self._mailboxes = MailboxRuntime(self.home)
        self._state_lock = threading.RLock()
        self._pending_ready = False
        self._pending: dict[str, dict[str, Any]] = {}
        self._channel_ready = False
        # One clock thread ticks every second and checks all Router due items.
        self._clock_lock = threading.Lock()
        self._clock_stop = threading.Event()
        self._clock_thread: threading.Thread | None = None
        self._clock_budget_poll = False
        self._last_budget_poll_at: float | None = None
        self._retention_lock = threading.Lock()
        self._retention_last = 0.0
        self._retention_thread: threading.Thread | None = None

    def start(self) -> None:
        cfg.ensure_layout(self.home)
        for marker in (self.home / "states").glob("*/running"):
            try:
                marker.unlink()
            except OSError:
                pass
        prompts.write_system_prompt(self.home)
        self._ensure_agent_runtime()
        self._ensure_pending_loaded()
        for plugin in plugin_registry.list_plugins(self.home):
            if plugin["enabled"]:
                try:
                    plugin_registry.prepare_dependencies(self.home, plugin)
                except plugin_registry.PluginError as exc:
                    print(exc, file=sys.stderr, flush=True)
                    continue
                plugins.init_plugin(self.home, plugin)
        records = cfg.list_agent_records(self.home)
        if records:
            with ThreadPoolExecutor(max_workers=min(8, len(records))) as pool:
                list(pool.map(lambda record: plugins.init_agent(self.home, record), records))
        try:
            retention.cleanup(self.home, now=cfg.now())
            self._retention_last = cfg.now()
        except Exception as exc:  # noqa: BLE001
            self._poll_log(component="retention", error=f"startup cleanup: {exc}")
        for record in records:
            self.worker_for(str(record["id"]))
        self._ensure_channel_runtime()
        self._ensure_runtime_clock(budget_poll=self._budget_poll_interval() > 0)

    def close(self) -> None:
        self._closed = True
        self._clock_stop.set()
        clock = self._clock_thread
        if clock is not None and clock is not threading.current_thread():
            clock.join(timeout=2)
        with self._lock:
            workers = list(self._workers.values())
            self._workers.clear()
        for worker in workers:
            worker.stop()

    # ---- unified runtime clock ------------------------------------------------------------------------------------ #
    def _budget_poll_interval(self) -> float:
        raw = cfg.read_config(self.home).get("budget_poll_interval_s", 30)
        if isinstance(raw, bool):
            return 30.0
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return 30.0
        return max(0.0, value)

    def _ensure_runtime_clock(self, *, budget_poll: bool = False) -> None:
        with self._clock_lock:
            if self._closed:
                raise ValueError("router is closed")
            if budget_poll:
                self._clock_budget_poll = True
            if self._clock_thread is not None and self._clock_thread.is_alive():
                return
            self._clock_stop.clear()
            self._clock_thread = threading.Thread(
                target=self._clock_loop,
                name="multi-freehand-clock",
                daemon=True,
            )
            self._clock_thread.start()

    def _clock_loop(self) -> None:
        while not self._clock_stop.is_set():
            self._tick_runtime()
            if self._clock_stop.wait(RUNTIME_CLOCK_INTERVAL_S):
                return

    def _tick_runtime(self, now: float | None = None) -> None:
        tick_now = cfg.now() if now is None else float(now)
        try:
            self._deliver_due_mailbox_messages(tick_now)
        except Exception as exc:  # noqa: BLE001
            self._poll_log(component="scheduler", error=f"mailbox delayed queue: {exc}")
        try:
            self._expire_pending_requests(tick_now)
        except Exception as exc:  # noqa: BLE001
            self._poll_log(component="scheduler", error=f"pending requests: {exc}")
        try:
            self._tick_budget(tick_now)
        except Exception as exc:  # noqa: BLE001
            self._poll_log(component="runtime", error=f"budget tick: {exc}")
        try:
            self._poll_budget_if_due(tick_now)
        except Exception as exc:  # noqa: BLE001
            self._poll_log(component="runtime", error=f"budget poll: {exc}")
        try:
            self.archive_pending_tasks(tick_now)
        except Exception as exc:  # noqa: BLE001
            self._poll_log(component="scheduler", error=f"pending archive: {exc}")
        try:
            self._maybe_retention(tick_now)
        except Exception as exc:  # noqa: BLE001
            self._poll_log(component="retention", error=f"schedule cleanup: {exc}")

    def request_retention(self) -> None:
        self._retention_last = 0.0

    def _maybe_retention(self, now: float) -> None:
        if self._closed:
            return
        if self._retention_last and now - self._retention_last < retention.CLEANUP_INTERVAL_S:
            return
        with self._retention_lock:
            if self._retention_thread is not None and self._retention_thread.is_alive():
                return
            self._retention_last = now
            thread = threading.Thread(
                target=self._run_retention,
                args=(now,),
                name="multi-freehand-retention",
                daemon=True,
            )
            self._retention_thread = thread
            thread.start()

    def _run_retention(self, now: float) -> None:
        def guard(agent_id: str, action: Callable[[], Any]) -> bool:
            worker = self._workers.get(agent_id)
            return False if worker is None else worker.run_guarded(action)

        try:
            retention.cleanup(self.home, now=now, guard=guard)
        except Exception as exc:  # noqa: BLE001
            self._poll_log(component="retention", error=f"cleanup: {exc}")
        finally:
            with self._retention_lock:
                self._retention_thread = None

    def _poll_budget_if_due(self, now: float) -> None:
        if not self._clock_budget_poll:
            return
        interval = self._budget_poll_interval()
        if interval <= 0:
            return
        if self._last_budget_poll_at is not None and now - self._last_budget_poll_at < interval:
            return
        self._last_budget_poll_at = now
        self.poll_once()

    def request_budget_poll(self) -> None:
        """Re-evaluate wake/budget settings on the next runtime clock tick."""
        with self._clock_lock:
            self._last_budget_poll_at = None

    def _poll_log(self, **fields: Any) -> None:
        try:
            cfg.append_jsonl(
                self.home / "runtime" / "poll-events.jsonl",
                {"ts": cfg.now(), **fields},
            )
        except OSError:
            pass

    def poll_snapshot(self, now_ms: int | None = None) -> dict[str, Any]:
        if now_ms is None:
            now = cfg.now()
            now_ms = int(now * 1000)
        else:
            now_ms = int(now_ms)
            now = now_ms / 1000.0
        agents: list[dict[str, Any]] = []
        for record in self.records():
            agent_id = str(record["id"])
            session_root = cfg.session_dir(self.home, agent_id)
            meta = cfg.read_json(session_root / ".state" / "meta.json", {})
            if not isinstance(meta, dict):
                meta = {}

            def number(key: str) -> Any:
                value = meta.get(key, 0)
                return value if isinstance(value, (int, float)) and not isinstance(value, bool) else 0

            worker = self._workers.get(agent_id)
            busy = worker.is_busy() if worker is not None else cfg.running_path(self.home, agent_id).exists()
            pending = self.pending_agent_count(agent_id)
            agents.append(
                {
                    **record,
                    "address": f"agent:{agent_id}",
                    "busy": busy,
                    "pending": pending,
                    "usage": {
                        "model_calls": number("model_calls"),
                        "turns": number("turn"),
                        "input_tokens": number("input_tokens"),
                        "cached_tokens": number("cached_tokens"),
                        "cache_write_tokens": number("cache_write_tokens"),
                        "output_tokens": number("output_tokens"),
                        "reasoning_tokens": number("reasoning_tokens"),
                        "cost_usd": number("cost_usd"),
                        "cost_known": bool(meta.get("cost_known", True)),
                    },
                }
            )
        return {
            "generated_at": now,
            "now_ms": now_ms,
            "home": str(self.home),
            "url": self.url,
            "agents": agents,
        }

    # ---- periodic budget wake -------------------------------------------------------------------------------------- #
    def _budget_state_path(self) -> Path:
        return self.home / "runtime" / "budget.json"

    def _budget_settings(self) -> dict[str, Any]:
        value = cfg.read_config(self.home).get("budget", {})
        return budget.settings(value)

    def _load_budget_state(self) -> dict[str, Any]:
        data = cfg.read_json(self._budget_state_path(), {})
        state = dict(DEFAULT_BUDGET_STATE)
        if isinstance(data, dict):
            for key in DEFAULT_BUDGET_STATE:
                if key in data:
                    state[key] = data[key]
        raw_last_wake = state.get("lastWakeAt")
        state["lastWakeAt"] = (
            {
                str(address): float(at)
                for address, at in raw_last_wake.items()
                if isinstance(at, (int, float)) and not isinstance(at, bool)
            }
            if isinstance(raw_last_wake, dict)
            else {}
        )
        return state

    def _save_budget_state(self, state: dict[str, Any]) -> None:
        cfg.write_json(self._budget_state_path(), {"version": 1, **state})

    def _snapshot_now_ms(self, snapshot: dict[str, Any]) -> int:
        raw_now = snapshot.get("now_ms")
        if isinstance(raw_now, (int, float)) and not isinstance(raw_now, bool) and math.isfinite(float(raw_now)):
            return int(raw_now)
        return int(cfg.now() * 1000)

    def _settle_budget_locked(
        self,
        state: dict[str, Any],
        usage: tuple[float, float, bool],
        now_ms: int,
        settings: dict[str, Any],
    ) -> None:
        today = _budget_day(now_ms)
        total_usd, today_usd, cost_known = usage
        total_yuan = total_usd * settings["usdToCny"]
        today_yuan = today_usd * settings["usdToCny"]
        cap = settings["capYuan"]
        state["capYuan"] = cap
        state["lastCostKnown"] = cost_known
        state["today"] = today
        state["spentTodayYuan"] = round(max(0.0, today_yuan), 6)
        raw_balance = state.get("balanceYuan")
        if (
            isinstance(raw_balance, bool)
            or not isinstance(raw_balance, (int, float))
            or not math.isfinite(float(raw_balance))
        ):
            state["balanceYuan"] = round(min(cap, max(0.0, cap - total_yuan)), 6)
            state["lastTotalCostYuan"] = round(total_yuan, 6)
            state["lastTickAt"] = now_ms
            return
        balance = float(raw_balance)
        raw_tick = state.get("lastTickAt")
        last_tick = (
            float(raw_tick)
            if isinstance(raw_tick, (int, float)) and not isinstance(raw_tick, bool)
            else 0.0
        )
        elapsed_s = max(0.0, (now_ms - last_tick) / 1000.0) if last_tick else 0.0
        balance = min(cap, balance + elapsed_s * settings["refillYuanPerMinute"] / 60.0)
        raw_total = state.get("lastTotalCostYuan")
        last_total = (
            float(raw_total)
            if isinstance(raw_total, (int, float)) and not isinstance(raw_total, bool)
            else total_yuan
        )
        delta = total_yuan - last_total
        if delta > 0:
            balance = max(0.0, balance - delta)
        state["balanceYuan"] = round(min(cap, max(0.0, balance)), 6)
        state["lastTotalCostYuan"] = round(total_yuan, 6)
        state["lastTickAt"] = now_ms

    def pet_status(self) -> dict:
        snapshot = self.poll_snapshot()
        settings = self._budget_settings()
        with self._budget_lock:
            usage = self._usage_tracker.refresh(snapshot["now_ms"])
            state = self._load_budget_state()
            # 只推算本次读数，不推进结算游标或触发唤醒。
            self._settle_budget_locked(state, usage, snapshot["now_ms"], settings)
        return {"balance": state["balanceYuan"] if settings["enabled"] else None,
                "cap": settings["capYuan"], "spent": state["spentTodayYuan"],
                "known": usage[2], "active": [a["id"] for a in snapshot["agents"] if a["busy"]]}

    def _tick_budget(self, now_s: float) -> None:
        if not self._clock_budget_poll:
            return
        settings = self._budget_settings()
        if not settings["enabled"]:
            return
        now_ms = int(now_s * 1000)
        usage = self._usage_tracker.refresh(now_ms)
        with self._budget_lock:
            state = self._load_budget_state()
            self._settle_budget_locked(state, usage, now_ms, settings)
            self._save_budget_state(state)

    def _facts_for_agent(self, agent_id: str) -> dict[str, Any]:
        try:
            record = self.record(agent_id)
        except ValueError:
            return {}
        facts, errors = plugins.collect_facts(self.home, record, url=self.url)
        for plugin_id, error in errors:
            self._poll_log(component=plugin_id, error=f"facts failed: {error}")
        return facts

    def _attach_facts(self, envelope: dict[str, Any], agent_id: str) -> None:
        facts = self._facts_for_agent(agent_id)
        if not facts:
            return
        existing = envelope.get("attachment") if isinstance(envelope.get("attachment"), dict) else {}
        existing_facts = existing.get("facts") if isinstance(existing.get("facts"), dict) else {}
        envelope["attachment"] = {**existing, "facts": {**existing_facts, **facts}}

    def _poll_budget(self, snapshot: dict[str, Any]) -> list[dict[str, Any]]:
        settings = self._budget_settings()
        if not settings["enabled"]:
            return []
        now_ms = self._snapshot_now_ms(snapshot)
        usage = self._usage_tracker.refresh(now_ms)
        with self._budget_lock:
            state = self._load_budget_state()
            self._settle_budget_locked(state, usage, now_ms, settings)
            state["lastPollAt"] = now_ms

            cap = settings["capYuan"]
            balance = float(state.get("balanceYuan") or 0.0)
            spent_today = float(state.get("spentTodayYuan") or 0.0)
            cost_known = bool(state.get("lastCostKnown", True))
            threshold = settings["thresholdYuan"]
            if balance <= threshold:
                self._save_budget_state(state)
                return []
            ratio = min(1.0, max(0.0, balance / cap))
            interval = settings["intervalSeconds"]

            target = settings["target"]
            agents = snapshot.get("agents") if isinstance(snapshot.get("agents"), list) else []
            targets = [
                agent
                for agent in agents
                if isinstance(agent, dict)
                and agent.get("kind") == "chat"
                and isinstance(agent.get("address"), str)
            ]
            if target:
                matched = [agent for agent in targets if agent.get("address") == target]
                if matched:
                    targets = matched
            targets = [
                agent
                for agent in targets
                if agent.get("wake_enabled", True) is not False
            ]
            if not targets:
                self._save_budget_state(state)
                return []

            idle_targets: list[dict[str, Any]] = []
            for target_agent in targets:
                pending = target_agent.get("pending")
                pending = pending if isinstance(pending, int) and not isinstance(pending, bool) else 0
                if not target_agent.get("busy") and pending <= 0:
                    idle_targets.append(target_agent)
            if not idle_targets:
                self._save_budget_state(state)
                return []

            last_sent_at = state.get("lastSentAt")
            last_sent_at = (
                float(last_sent_at)
                if isinstance(last_sent_at, (int, float)) and not isinstance(last_sent_at, bool)
                else 0.0
            )
            due = not last_sent_at or now_ms - last_sent_at >= interval * 1000
            if not due:
                self._save_budget_state(state)
                return []

            interval_ms = int(interval * 1000)
            eligible_targets: list[dict[str, Any]] = []
            for target_agent in idle_targets:
                last_active_ms = _last_event_ts_ms(
                    cfg.events_path(self.home, str(target_agent["id"]))
                )
                if last_active_ms is None or now_ms - last_active_ms >= interval_ms:
                    eligible_targets.append(target_agent)
            if not eligible_targets:
                self._save_budget_state(state)
                return []

            # Do not keep replaying an unchanged custom wake after a normal text-only
            # completion. It is still eligible again after a user delivery, a changed
            # prompt, or a turn that actually produced a tool result.
            eligible_targets = [
                agent for agent in eligible_targets
                if not (
                    str(agent.get("wake_prompt") or "").strip()
                    and _last_budget_wake_stalled(
                        cfg.events_path(self.home, str(agent["id"])),
                        str(agent.get("wake_prompt") or "").strip(),
                    )
                )
            ]
            if not eligible_targets:
                self._save_budget_state(state)
                return []

            last_wake_at = state["lastWakeAt"]
            selected = min(eligible_targets, key=lambda agent: _budget_wake_priority(agent, last_wake_at))
            selected_address = str(selected["address"])
            custom_prompt = str(selected.get("wake_prompt") or "").strip()
            budget_payload = {
                "balanceYuan": round(balance, 6),
                "capYuan": cap,
                "spentTodayYuan": round(spent_today, 6),
                "remainingRatio": round(ratio, 4),
                "low": False,
                "costKnown": cost_known,
            }
            envelope: dict[str, Any] = {
                "source": BUDGET_WAKE_SOURCE,
                "target": selected_address,
                "description": "budget high wake",
                "delivery": "queue",
                "message": {"text": "You are awake."},
                "attachment": {"budget": budget_payload, "recomand": custom_prompt},
            }
            state["lastSentAt"] = now_ms
            state["lastNoticeKind"] = "high"
            state["lastTarget"] = selected_address
            state["lastWakeAt"][selected_address] = now_ms
            state["sentCount"] = int(state.get("sentCount") or 0) + 1
            self._save_budget_state(state)
        self._attach_facts(envelope, str(selected["id"]))
        return [self.send(envelope)]

    def poll_once(self, now_ms: int | None = None) -> list[dict[str, Any]]:
        snapshot = self.poll_snapshot(now_ms=now_ms)
        try:
            return self._poll_budget(snapshot)
        except Exception as exc:  # noqa: BLE001
            self._poll_log(component="router", error=f"budget poll failed: {exc}")
            return []

    def new_agent(self, root: Path, agent_id: str) -> Any:
        return self.agent_factory(Path(root), agent_id)

    def worker_for(self, agent_id: str) -> Worker:
        record = cfg.read_agent_record(self.home, agent_id)
        if record is None:
            raise ValueError(f"unknown agent: {agent_id}")
        with self._lock:
            worker = self._workers.get(agent_id)
            if worker is None:
                worker = Worker(self, record)
                self._workers[agent_id] = worker
            worker.start()
            return worker

    def _completed_at(self, record):
        task_id = record["id"]
        worker = self._workers.get(task_id)
        if ((worker and not worker.merge_idle()) or cfg.running_path(self.home, task_id).exists()
                or self._mailboxes.involves(task_id)):
            return None
        address = f"agent:{task_id}"
        self._ensure_pending_loaded()
        with self._state_lock:
            if any(address in (p.get("source"), p.get("target")) for p in self._pending.values()):
                return None
        path = cfg.events_path(self.home, task_id)
        try:
            with path.open("rb") as f:
                f.seek(max(0, path.stat().st_size - 65536))
                lines = f.read().splitlines()
            last = json.loads(lines[-1]) if lines else {}
        except (FileNotFoundError, ValueError, UnicodeError):
            return None
        if last.get("kind") == "turn_end" and last.get("status") in ("done", "replied"):
            return last["ts"]
        return None

    def _task_archive_grace_s(self) -> float:
        return cfg.task_archive_grace_hours(cfg.read_config(self.home)) * 3600.0

    def merge_hint(self, chat_id: str) -> str:
        owned = [r for r in cfg.list_agent_records(self.home)
                 if r.get("kind") == "task" and r.get("created_by") == f"agent:{chat_id}"
                 and not r.get("archive_pending")]
        if len(owned) <= 32:
            return ""
        cutoff = cfg.now() - self._task_archive_grace_s()
        eligible = [(at, r["id"]) for r in owned
                    if (at := self._completed_at(r)) is not None and at < cutoff]
        if len(eligible) <= 32:
            return ""
        return (f"You have {len(eligible)} completed Tasks finished more than 1 hour ago. Review the AGENT.md and skills/ of "
                f"{min(eligible)[1]}, the earliest completed Task, retain useful material, then call merge.")

    def archive_pending_tasks(self, now: float | None = None) -> list[str]:
        current = cfg.now() if now is None else float(now)
        grace = self._task_archive_grace_s()
        archived: list[str] = []
        for record in cfg.list_agent_records(self.home):
            if record.get("kind") != "task" or not record.get("archive_pending"):
                continue
            task_id = str(record.get("id") or "")
            actor = str(record.get("created_by") or "")
            if not task_id or not actor.startswith("agent:"):
                continue
            chat = cfg.read_agent_record(self.home, actor.removeprefix("agent:"))
            if not chat or chat.get("kind") != "chat":
                continue
            completed_at = self._completed_at(record)
            if completed_at is None or current < completed_at + grace:
                continue
            try:
                result = self.merge_task(actor, task_id, now=current)
            except (ValueError, PermissionError):
                continue
            if result.get("archive"):
                archived.append(task_id)
        return archived

    def merge_task(self, actor: str, task_id: str, *, now: float | None = None) -> dict:
        current = cfg.now() if now is None else float(now)
        cfg.validate_agent_id(task_id)
        with self._lock:
            record = cfg.read_agent_record(self.home, task_id)
            if not record or record.get("kind") != "task" or record.get("created_by") != actor:
                raise PermissionError("merge requires a Task belonging to the calling Chat")
            chat = cfg.read_agent_record(self.home, actor.removeprefix("agent:"))
            if not chat or chat.get("kind") != "chat":
                raise ValueError("merge requires a completed, idle Task with no outstanding deliveries")
            completed_at = self._completed_at(record)
            if completed_at is None:
                raise ValueError("merge requires a completed, idle Task with no outstanding deliveries")
            archive_after = float(completed_at) + self._task_archive_grace_s()
            if current < archive_after:
                if not record.get("archive_pending") or record.get("archive_after") != archive_after:
                    cfg.write_agent_record(
                        self.home,
                        {**record, "archive_pending": True, "archive_after": archive_after},
                    )
                return {"id": task_id, "archive": None, "pending": True}
            root = cfg.state_dir(self.home, chat["id"]) / "merged"
            root.mkdir(parents=True, exist_ok=True)
            archive = root / f"{task_id}-{uuid.uuid4().hex}"
            with tempfile.TemporaryDirectory(dir=root) as tmp:
                dest = Path(tmp) / "archive"
                dest.mkdir()
                shutil.copy2(cfg.record_path(self.home, task_id), dest / "record.json")
                # 归档不保留 journal，保留按日汇总的费用供预算重算。
                days = {}
                unknown_days: set[str] = set()
                unknown_undated = False
                for row in cfg.read_jsonl(cfg.session_dir(self.home, task_id) / "log/journal.jsonl"):
                    if row.get("kind") != "model_call":
                        continue
                    cost = row.get("cost_usd")
                    if type(cost) in (int, float) and math.isfinite(cost):
                        day = _budget_day(int(row["ts"] * 1000))
                        days[day] = days.get(day, 0) + cost
                        continue
                    ts = row.get("ts")
                    if isinstance(ts, (int, float)) and not isinstance(ts, bool) and math.isfinite(float(ts)):
                        unknown_days.add(_budget_day(int(float(ts) * 1000)))
                    else:
                        unknown_undated = True
                known = not unknown_days and not unknown_undated
                if days or not known:
                    model_usage = {"days": days, "known": known, "unknown_days": sorted(unknown_days)}
                    if unknown_undated:
                        model_usage["unknown_undated"] = True
                    cfg.write_json(dest / "record.json", {**record, "model_usage": model_usage})
                os.link(cfg.events_path(self.home, task_id), dest / "events.jsonl")
                trace = cfg.state_dir(self.home, task_id) / "trace"
                if trace.exists():
                    shutil.copytree(trace, dest / "trace", copy_function=os.link)
                with self._usage_tracker._lock:
                    dest.rename(archive)
                    self.delete_agent(task_id)
            return {"id": task_id, "archive": str(archive)}

    @_serialized
    def delete_agent(self, agent_id: str) -> dict[str, Any]:
        cfg.validate_agent_id(agent_id)
        record = cfg.read_agent_record(self.home, agent_id)
        if record is None:
            raise ValueError(f"unknown agent: {agent_id}")
        kind = record.get("kind")
        if kind not in ("chat", "task"):
            raise ValueError(f"only Chat and Task agents can be deleted: {agent_id}")
        if self.agent_has_pending(agent_id):
            raise ValueError(f"agent {agent_id} has pending deliveries; wait until it is idle before deleting")
        with self._lock:
            worker = self._workers.get(agent_id)
        if worker is not None and worker.is_busy():
            raise ValueError(f"agent {agent_id} is busy; wait until its current turn ends before deleting")
        if cfg.running_path(self.home, agent_id).exists():
            raise ValueError(f"agent {agent_id} is running; wait until its current turn ends before deleting")
        self._mailboxes.remove_agent(agent_id)
        self._remove_agent_pending(agent_id)
        with self._lock:
            worker = self._workers.pop(agent_id, None)
        if worker is not None:
            worker.stop()
        return cfg.delete_agent(self.home, agent_id)

    # ---- unified pending requests ---------------------------------------------------------------------------------- #
    def _pending_path(self) -> Path:
        return self.home / "runtime" / "pending-requests.json"

    def _ensure_pending_loaded(self) -> None:
        with self._state_lock:
            if self._pending_ready:
                return
            self._pending_ready = True
            data = cfg.read_json(self._pending_path(), {})
            items = data.get("requests") if isinstance(data, dict) else None
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, dict) and isinstance(item.get("id"), str):
                        self._pending[item["id"]] = dict(item)

    def _save_pending_locked(self) -> None:
        cfg.write_json(
            self._pending_path(),
            {"version": 1, "requests": list(self._pending.values())},
        )

    def _add_pending(self, request: dict[str, Any]) -> None:
        with self._state_lock:
            self._ensure_pending_loaded()
            self._pending[str(request["id"])] = dict(request)
            self._save_pending_locked()
            if request.get("kind") == "channel" and request.get("channel") == "local":
                self._deliver_local(request)

    def _deliver_local(self, request):
        # 持久记录保持 queued，写入和确认之间重启可用同一 ID 重放。
        self._pending[request["id"]]["stage"] = "sending"
        try:
            local_channel.deliver(self.home, request)
        except TimeoutError as exc:
            self.channel_send_result(request["id"], "timeout", error=str(exc))
        except (ValueError, OSError, sqlite3.Error) as exc:
            self.channel_send_result(request["id"], "failed", error=str(exc))
        else:
            self.channel_send_result(request["id"], "ok", message_id=request["id"])

    def _remove_agent_pending(self, agent_id: str) -> None:
        address = f"agent:{agent_id}"
        with self._state_lock:
            self._ensure_pending_loaded()
            removed = False
            for request_id, request in list(self._pending.items()):
                if (
                    request.get("target_id") == agent_id
                    or request.get("target") == address
                    or request.get("source") == address
                ):
                    self._pending.pop(request_id, None)
                    removed = True
            if removed:
                self._save_pending_locked()

    def _pop_pending(self, request_id: str) -> dict[str, Any] | None:
        with self._state_lock:
            self._ensure_pending_loaded()
            request = self._pending.pop(str(request_id), None)
            if request is not None:
                self._save_pending_locked()
            return request

    def _timeout_notice(self, request: dict[str, Any], error: str | None = None) -> dict[str, Any]:
        timeout = request.get("timeout_s")
        notice: dict[str, Any] = {
            "type": "message_timeout",
            "status": "timeout",
            "timeout": timeout,
            "description": request.get("description") or "",
            "target": request.get("target"),
            "error": error or f"message timed out after {timeout}s",
        }
        if request.get("kind") == "channel":
            notice["channel"] = request.get("channel")
            notice["account"] = request.get("account")
            notice["peer"] = request.get("peer")
        return notice

    def _failure_notice(
        self,
        request: dict[str, Any],
        status: str,
        error: str,
        exit_code: int | None = None,
    ) -> dict[str, Any]:
        notice: dict[str, Any] = {
            "type": "message_failed",
            "status": status,
            "timeout": request.get("timeout_s"),
            "description": request.get("description") or "",
            "target": request.get("target"),
            "channel": request.get("channel"),
            "account": request.get("account"),
            "peer": request.get("peer"),
            "error": error or "",
        }
        if exit_code is not None:
            notice["exit_code"] = exit_code
        return notice

    def _notify_source(self, request: dict[str, Any], notice: dict[str, Any]) -> None:
        if request.get("kind") == "channel":
            self._notify_agent_note(
                str(request.get("source") or ""),
                messages.channel_send_notice(notice),
                log_channel=True,
            )
            return
        self._notify_agent(
            str(request.get("source") or ""),
            str(request.get("target") or ""),
            notice,
        )

    def _expire_pending_requests(self, now: float) -> None:
        self._ensure_pending_loaded()
        expired: list[dict[str, Any]] = []
        stale: list[dict[str, Any]] = []
        with self._state_lock:
            for request_id, request in list(self._pending.items()):
                if request.get("kind") == "channel" and request.get("stage") == "sending":
                    started = request.get("started_at")
                    if (
                        isinstance(started, (int, float))
                        and not isinstance(started, bool)
                        and float(started) + CHANNEL_SEND_EXECUTION_CAP <= now
                    ):
                        stale.append(self._pending.pop(request_id))
                        continue
                deadline = request.get("deadline_at")
                if not isinstance(deadline, (int, float)) or isinstance(deadline, bool):
                    continue
                if float(deadline) > now:
                    continue
                expired.append(self._pending.pop(request_id))
            if expired or stale:
                self._save_pending_locked()
        for request in stale:
            self._notify_source(
                request,
                self._failure_notice(
                    request,
                    "unknown",
                    "channel worker did not report a send result before the execution cap",
                ),
            )
        for request in expired:
            if request.get("kind") == "agent":
                target_id = str(request.get("target_id") or "")
                if target_id:
                    self._mailboxes.cancel_delivery(target_id, str(request.get("id") or ""))
            self._notify_source(request, self._timeout_notice(request))

    def _match_reply(self, source: str, target: str, message: Any) -> list[dict[str, Any]]:
        """Match an agent reply (source -> target) against reverse pending requests."""
        self._ensure_pending_loaded()
        now = time.time()
        matched: list[dict[str, Any]] = []
        with self._state_lock:
            for request_id, request in list(self._pending.items()):
                if request.get("kind") != "agent":
                    continue
                if request.get("source") != target or request.get("target") != source:
                    continue
                deadline = request.get("deadline_at")
                if (
                    isinstance(deadline, (int, float))
                    and not isinstance(deadline, bool)
                    and float(deadline) <= now
                ):
                    continue
                if not messages.message_matches_expect(request.get("expect"), message):
                    continue
                matched.append(self._pending.pop(request_id))
            if matched:
                self._save_pending_locked()
        return matched

    def turn_expect_count(self, agent_id: str, delivery_ids: list[str]) -> int:
        self._expire_pending_requests(time.time())
        self._ensure_pending_loaded()
        wanted = {str(item) for item in delivery_ids if isinstance(item, str) and item}
        if not wanted:
            return 0
        count = 0
        with self._state_lock:
            for delivery_id in wanted:
                request = self._pending.get(delivery_id)
                if not isinstance(request, dict):
                    continue
                if request.get("kind") != "agent" or request.get("target_id") != agent_id:
                    continue
                if request.get("expect") is None:
                    continue
                count += 1
        return count

    # ---- Router-owned agent mailboxes ------------------------------------------------------------------------------ #
    def _ensure_agent_runtime(self) -> None:
        self._mailboxes.ensure_ready()

    @_serialized
    def enqueue_agent(
        self,
        agent_id: str,
        delivery: dict[str, Any],
        *,
        request: dict[str, Any] | None = None,
    ) -> str:
        if cfg.read_agent_record(self.home, agent_id) is None:
            raise ValueError(f"unknown agent: {agent_id}")
        self._ensure_agent_runtime()
        delivery_id = str(delivery.get("id") or uuid.uuid4().hex)
        delivery["id"] = delivery_id
        if request is not None:
            record = dict(request)
            record["id"] = delivery_id
            self._add_pending(record)
        try:
            self._mailboxes.enqueue(agent_id, delivery)
        except Exception:
            if request is not None:
                self._pop_pending(delivery_id)
            raise
        self.worker_for(agent_id).wake()
        return delivery_id

    def agent_has_pending(self, agent_id: str) -> bool:
        self._ensure_agent_runtime()
        return self._mailboxes.has_pending(agent_id)

    def take_agent_pending(
        self,
        agent_id: str,
        deliveries: tuple[str, ...] | None = None,
    ) -> list[dict[str, Any]]:
        self._expire_pending_requests(time.time())
        self._ensure_agent_runtime()
        return self._mailboxes.take_pending(agent_id, deliveries)

    def pending_agent_count(self, agent_id: str) -> int:
        self._ensure_agent_runtime()
        return self._mailboxes.pending_count(agent_id)

    def take_unreminded_deliveries(self, agent_id: str) -> dict[str, int]:
        """Return remind-delivery total/unreminded queue counts and mark unreminded ones as reminded."""
        self._ensure_agent_runtime()
        return self._mailboxes.take_unreminded(agent_id)

    def _schedule_mailbox_delivery(
        self, item: dict[str, Any], delay_s: float, target: str, deliver_at: float
    ) -> dict[str, Any]:
        if self._closed:
            raise ValueError("router is closed")
        self._ensure_agent_runtime()
        self._mailboxes.schedule_delayed(item)
        self._ensure_runtime_clock()
        return {
            "scheduled": True,
            "accepted": True,
            "id": item["id"],
            "target": target,
            "delay_s": float(delay_s),
            "deliver_at": deliver_at,
        }

    def _agent_request(
        self,
        agent_id: str,
        delivery: dict[str, Any],
        now: float,
    ) -> dict[str, Any] | None:
        timeout_s = delivery.get("timeout_s")
        expect = delivery.get("expect")
        if timeout_s is None and expect is None:
            return None
        return {
            "kind": "agent",
            "source": delivery.get("source"),
            "target": delivery.get("target"),
            "target_id": agent_id,
            "description": delivery.get("description") or "",
            "timeout_s": timeout_s,
            "expect": expect,
            "created_at": now,
            "deadline_at": now + float(timeout_s) if timeout_s is not None else None,
        }

    def _deliver_delayed_mailbox_item(self, item: dict[str, Any], now: float) -> dict[str, Any]:
        kind = item.get("kind")
        source = str(item.get("source") or "")
        target = str(item.get("target") or "")
        description = str(item.get("description") or "")
        timeout_s = item.get("timeout_s")
        if kind == "agent":
            agent_id = str(item.get("target_id") or "")
            if not agent_id or cfg.read_agent_record(self.home, agent_id) is None:
                raise ValueError(f"unknown target agent: {agent_id or target}")
            delivery = dict(item.get("delivery") or {})
            delivery["source"] = str(delivery.get("source") or source)
            delivery["target"] = str(delivery.get("target") or target)
            delivery["delivery"] = delivery.get("delivery") or "queue"
            delivery["description"] = description
            if timeout_s is not None:
                delivery["timeout_s"] = timeout_s
            self._match_reply(source, target, delivery.get("message"))
            request = self._agent_request(agent_id, delivery, now)
            delivery_id = self.enqueue_agent(agent_id, delivery, request=request)
            return {"delivered": "agent", "agent": agent_id, "id": delivery_id}
        if kind == "channel":
            message = _validate_channel_message(item.get("message"))
            job_id = uuid.uuid4().hex
            record = {
                "id": job_id,
                "kind": "channel",
                "stage": "queued",
                "source": source,
                "target": target,
                "description": description,
                "timeout_s": timeout_s,
                "expect": None,
                "channel": item.get("channel"),
                "account": item.get("account"),
                "peer": item.get("peer"),
                "message": message,
                "created_at": now,
                "deadline_at": now + float(timeout_s) if timeout_s is not None else None,
            }
            self._ensure_channel_runtime()
            self._add_pending(record)
            if timeout_s is not None:
                self._ensure_runtime_clock()
            return {
                "queued": True,
                "accepted": True,
                "delivered": "channel",
                "target": target,
                "id": job_id,
            }
        raise ValueError(f"unknown delayed mailbox target kind: {kind!r}")

    @_serialized
    def _deliver_due_mailbox_messages(self, now: float) -> None:
        self._ensure_agent_runtime()
        for item in self._mailboxes.take_due_delayed(now):
            try:
                result = self._deliver_delayed_mailbox_item(item, now)
            except Exception as exc:  # noqa: BLE001
                self._mailboxes.log_delayed(
                    job=item["id"],
                    target=str(item.get("target") or ""),
                    error=f"{exc.__class__.__name__}: {exc}",
                )
                continue
            self._mailboxes.log_delayed(
                job=item["id"],
                target=str(item.get("target") or ""),
                result=result,
            )

    def records(self) -> list[dict[str, Any]]:
        return cfg.list_agent_records(self.home)

    def record(self, agent_id: str) -> dict[str, Any]:
        record = cfg.read_agent_record(self.home, agent_id)
        if record is None:
            raise ValueError(f"unknown agent: {agent_id}")
        return record

    # ---- Chat binding ---------------------------------------------------------------------------------------------- #
    @_serialized
    def create_chat(
        self,
        channel: str,
        account: str,
        requester: str | None = None,
        title: str | None = None,
    ) -> dict[str, Any]:
        channel = str(channel or "").strip()
        account = str(account or "").strip()
        if not channel or not account:
            raise ValueError("channel and account are required for a Chat agent")
        messages.parse_address(messages.channel_address(channel, account))
        existing = cfg.find_chat(self.home, channel, account)
        if existing is not None:
            raise ValueError(
                f"a Chat already exists for channel {channel} account {account}: agent:{existing['id']}"
            )
        cfg.ensure_layout(self.home)
        chat_id = cfg.new_chat_id(self.home, channel, account)
        record: dict[str, Any] = {
            "id": chat_id,
            "kind": "chat",
            "channel": channel,
            "account": account,
            "title": plugins.chat_title(self.home, channel, account, title=title),
            "created_at": cfg.now(),
        }
        if requester:
            record["created_by"] = requester
        cfg.skill_dir(self.home, chat_id).mkdir(parents=True, exist_ok=True)
        cfg.ensure_agent_file(self.home, chat_id)
        plugins.init_agent(self.home, record)
        cfg.write_agent_record(self.home, record)
        return record

    # ---- Task creation (only Chat agents) --------------------------------------------------------------------------- #
    @_serialized
    def create_task(
        self,
        actor: str,
        title: str | None = None,
        description: str | None = None,
        skill: str | None = None,
        skill_file: str | None = None,
        task_id: str | None = None,
        transcript_items: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        actor_record = None
        if isinstance(actor, str) and actor.startswith("agent:"):
            actor_record = cfg.read_agent_record(self.home, actor[len("agent:"):])
        if not actor_record or actor_record.get("kind") != "chat":
            raise PermissionError(f"only Chat agents can create Task agents; actor {actor!r} is not a Chat")
        cfg.ensure_layout(self.home)
        if task_id:
            cfg.validate_agent_id(task_id)
            if cfg.read_agent_record(self.home, task_id) is not None:
                raise ValueError(f"agent id already exists: {task_id}")
            new_id = task_id
        else:
            new_id = cfg.next_task_id(self.home)
        if description is not None and not isinstance(description, str):
            raise ValueError("description must be text")
        skill_text: str | None = None
        if skill_file:
            path = Path(skill_file)
            if not path.exists():
                raise ValueError(f"skill file not found: {skill_file}")
            skill_text = path.read_text(encoding="utf-8")
        elif skill is not None:
            if not isinstance(skill, str):
                raise ValueError("skill must be text")
            skill_text = skill
        positioning = str(title or "").strip() or _skill_name(skill_text) or new_id
        skills = cfg.skill_dir(self.home, new_id)
        skills.mkdir(parents=True, exist_ok=True)
        if skill_text:
            name = re.sub(r"[^\w-]+", "-", _skill_name(skill_text) or positioning).strip("-")[:64] or "initial"
            cfg.write_text(skills / name / "SKILL.md", skill_text.rstrip() + "\n")
        cfg.ensure_agent_file(self.home, new_id)
        actor_address = f"agent:{actor_record['id']}"
        record: dict[str, Any] = {
            "id": new_id,
            "kind": "task",
            "description": description or "",
            "title": positioning,
            "created_by": actor_address,
            "delegator": actor_address,
            "created_at": cfg.now(),
        }
        plugins.init_agent(self.home, record)
        cfg.write_agent_record(self.home, record)
        if transcript_items is not None:
            session_root = cfg.session_dir(self.home, new_id)
            session_root.mkdir(parents=True, exist_ok=True)
            cfg.write_json(cfg.transcript_path(self.home, new_id), {"items": list(transcript_items)})
            cfg.write_json(
                session_root / ".state" / "meta.json",
                {"turn": 0, "status": "idle", "finish_summary": None, "step_boundaries": []},
            )
        return record

    # ---- channel send/expect runtime -------------------------------------------------------------------------------- #
    def _channel_log(self, **fields: Any) -> None:
        try:
            cfg.append_jsonl(
                self.home / "runtime" / "channel-events.jsonl",
                {"ts": cfg.now(), **fields},
            )
        except OSError:
            pass

    @_serialized
    def _ensure_channel_runtime(self) -> None:
        self._ensure_pending_loaded()
        recovery: list[tuple[dict[str, Any], dict[str, Any]]] = []
        with self._state_lock:
            if self._channel_ready:
                return
            self._channel_ready = True
            for request_id, request in list(self._pending.items()):
                if request.get("kind") != "channel":
                    continue
                stage = request.get("stage")
                if stage == "queued" and request.get("channel") == "local":
                    self._deliver_local(request)
                    continue
                if stage in ("queued", "sent"):
                    continue
                self._pending.pop(request_id)
                if stage == "sending":
                    recovery.append(
                        (
                            request,
                            self._failure_notice(
                                request,
                                "unknown",
                                "runtime restarted while the send was in progress; delivery is unknown",
                            ),
                        )
                    )
            if recovery:
                self._save_pending_locked()
        for request, notice in recovery:
            self._notify_source(request, notice)
        self._ensure_runtime_clock()

    def channel_take_ready(self, channel: str, account: str) -> dict[str, Any] | None:
        """Atomically move the oldest ready channel job for (channel, account) to sending."""
        channel = str(channel or "").strip()
        account = str(account or "").strip()
        if not channel or not account:
            raise ValueError("channel and account are required")
        if channel == "local":
            return None
        self._ensure_channel_runtime()
        self._expire_pending_requests(time.time())
        now = time.time()
        job: dict[str, Any] | None = None
        timed_out: list[dict[str, Any]] = []
        stale: list[dict[str, Any]] = []
        with self._state_lock:
            self._ensure_pending_loaded()
            for request_id, request in list(self._pending.items()):
                if request.get("kind") != "channel":
                    continue
                if request.get("channel") != channel or request.get("account") != account:
                    continue
                stage = request.get("stage")
                if stage == "sending":
                    started = request.get("started_at")
                    if (
                        isinstance(started, (int, float))
                        and not isinstance(started, bool)
                        and float(started) + CHANNEL_SEND_EXECUTION_CAP <= now
                    ):
                        stale.append(self._pending.pop(request_id))
                    continue
                if stage != "queued":
                    continue
                deadline = request.get("deadline_at")
                if (
                    isinstance(deadline, (int, float))
                    and not isinstance(deadline, bool)
                    and float(deadline) <= now
                ):
                    timed_out.append(self._pending.pop(request_id))
                    continue
                request["stage"] = "sending"
                request["started_at"] = now
                job = dict(request)
                break
            if job is not None or timed_out or stale:
                self._save_pending_locked()
        for request in timed_out:
            self._notify_source(request, self._timeout_notice(request))
        for request in stale:
            self._notify_source(
                request,
                self._failure_notice(
                    request,
                    "unknown",
                    "channel worker did not report a send result before the execution cap",
                ),
            )
        if job is None:
            return None
        return {
            "id": job["id"],
            "channel": job.get("channel"),
            "account": job.get("account"),
            "peer": job.get("peer"),
            "message": job.get("message"),
            "source": job.get("source"),
            "target": job.get("target"),
            "description": job.get("description"),
            "timeout_s": job.get("timeout_s"),
        }

    def channel_send_result(
        self,
        job_id: str,
        status: str,
        *,
        message_id: str | None = None,
        error: str | None = None,
        exit_code: int | None = None,
    ) -> dict[str, Any]:
        """Apply a channel worker's send result and emit failure/timeout receipts when needed."""
        job_id = str(job_id or "").strip()
        if not job_id:
            raise ValueError("job_id is required")
        status = str(status or "").strip()
        if status not in ("ok", "failed", "timeout", "unknown"):
            raise ValueError("status must be ok, failed, timeout or unknown")
        self._ensure_pending_loaded()
        request: dict[str, Any] | None = None
        notice: dict[str, Any] | None = None
        stage = "missing"
        with self._state_lock:
            current = self._pending.get(job_id)
            if (
                current is None
                or current.get("kind") != "channel"
                or current.get("stage") != "sending"
            ):
                return {"updated": False, "id": job_id}
            now = time.time()
            if status == "ok":
                deadline = current.get("deadline_at")
                if (
                    isinstance(deadline, (int, float))
                    and not isinstance(deadline, bool)
                    and float(deadline) <= now
                ):
                    request = self._pending.pop(job_id)
                    stage = "removed"
                    notice = self._timeout_notice(request)
                elif current.get("timeout_s") is not None:
                    current["stage"] = "sent"
                    current["sent_at"] = now
                    if isinstance(message_id, str) and message_id:
                        current["message_id"] = message_id
                    stage = "sent"
                else:
                    self._pending.pop(job_id, None)
                    stage = "removed"
                self._save_pending_locked()
            else:
                request = self._pending.pop(job_id)
                stage = "removed"
                self._save_pending_locked()
                if status == "timeout" and request.get("timeout_s") is None:
                    status = "failed"
                error_text = str(error or "")
                if not error_text:
                    if status == "timeout":
                        error_text = "send timed out"
                    elif status == "unknown":
                        error_text = "send outcome is unknown"
                    else:
                        error_text = "send failed"
                if status == "timeout":
                    notice = self._timeout_notice(request, error_text)
                else:
                    notice = self._failure_notice(request, status, error_text, exit_code)
        if request is not None and notice is not None:
            self._notify_source(request, notice)
        return {"updated": True, "id": job_id, "stage": stage}

    def _notify_agent(
        self,
        sender: str,
        source: str,
        message: dict[str, Any],
        *,
        log_channel: bool = False,
    ) -> None:
        def fail(**fields: Any) -> None:
            if log_channel:
                self._channel_log(sender=sender, notice=message, **fields)
            else:
                self._poll_log(component="agent", sender=sender, notice=message, **fields)

        if not isinstance(sender, str) or not sender.startswith("agent:"):
            fail(delivered=False, reason="sender is not an agent")
            return
        agent_id = sender[len("agent:"):]
        if cfg.read_agent_record(self.home, agent_id) is None:
            fail(delivered=False, reason="unknown agent")
            return
        delivery = {
            "source": source,
            "target": sender,
            "delivery": "queue",
            "message": message,
            "created_at": cfg.now(),
        }
        try:
            self.enqueue_agent(agent_id, delivery)
        except Exception as exc:  # noqa: BLE001
            fail(delivered=False, error=str(exc))

    @_serialized
    def _notify_agent_note(self, sender: str, note: str, *, log_channel: bool = False) -> None:
        def fail(**fields: Any) -> None:
            if log_channel:
                self._channel_log(sender=sender, notice=note, **fields)
            else:
                self._poll_log(component="agent", sender=sender, notice=note, **fields)

        if not isinstance(sender, str) or not sender.startswith("agent:"):
            fail(delivered=False, reason="sender is not an agent")
            return
        agent_id = sender[len("agent:"):]
        if cfg.read_agent_record(self.home, agent_id) is None:
            fail(delivered=False, reason="unknown agent")
            return
        try:
            self.worker_for(agent_id).queue_note(note)
        except Exception as exc:  # noqa: BLE001
            fail(delivered=False, error=str(exc))

    def _notify_sender(
        self,
        sender: str,
        channel: str,
        account: str,
        peer: str | None,
        message: dict[str, Any],
    ) -> None:
        self._notify_agent(
            sender,
            messages.channel_address(channel, account, peer),
            message,
            log_channel=True,
        )

    def _peer_matches(self, expected: Any, incoming: Any) -> bool:
        if expected in (None, ""):
            return True
        return str(expected) == str(incoming if incoming is not None else "")

    def _match_channel_expects(
        self,
        channel: str,
        account: str,
        peer: str | None,
        raw: dict[str, Any],
        *,
        bound: bool,
    ) -> list[dict[str, Any]]:
        self._ensure_pending_loaded()
        now = time.time()
        with self._state_lock:
            candidates = [
                dict(entry)
                for entry in self._pending.values()
                if entry.get("kind") == "channel"
                and entry.get("stage") in ("sending", "sent")
                and entry.get("channel") == channel
                and entry.get("account") == account
                and self._peer_matches(entry.get("peer"), peer)
                and (
                    entry.get("deadline_at") is None
                    or float(entry["deadline_at"]) > now
                )
            ]
        matched: list[dict[str, Any]] = []
        for entry in candidates:
            with self._state_lock:
                current = self._pending.get(str(entry.get("id")))
                if current is None:
                    continue
                self._pending.pop(str(entry.get("id")), None)
                self._save_pending_locked()
            matched.append(entry)
            if not bound:
                self._notify_sender(
                    str(entry.get("source") or ""),
                    channel,
                    account,
                    peer,
                    {
                        "type": "expect_matched",
                        "status": "matched",
                        "description": entry.get("description") or "",
                        "channel": channel,
                        "account": account,
                        "peer": peer,
                        "message": raw,
                    },
                )
        return matched

    # ---- messages -------------------------------------------------------------------------------------------------- #
    @_serialized
    def send(self, envelope: Any, caller: str | None = None) -> dict[str, Any]:
        env = messages.validate_envelope(envelope)
        if caller is not None and env["source"] != caller:
            raise ValueError(f"source must be your own address ({caller}), got {env['source']!r}")
        src = messages.parse_address(env["source"])
        if src["kind"] == "agent" and cfg.read_agent_record(self.home, src["id"]) is None:
            raise ValueError(f"unknown source agent: {src['id']}")
        tgt = messages.parse_address(env["target"])
        if tgt["kind"] == "plugin":
            raise ValueError(f"cannot send a message to plugin address: {env['target']!r}")
        delay_s = env.get("delay_s")
        timeout_s = env.get("timeout_s")
        description = env["description"]
        if tgt["kind"] == "channel":
            try:
                if tgt["channel"] != "local":
                    plugin_registry.require_channel_plugin(self.home, tgt["channel"])
            except plugin_registry.PluginError as exc:
                raise ValueError(str(exc)) from None
            message = _validate_channel_message(env.get("message"))
            expect = env.get("expect")
            if expect:
                raise ValueError(
                    "channel expect must be omitted or an empty map; "
                    "channel timeout_s waits for any inbound reply from the same peer"
                )
            if delay_s is not None:
                now = cfg.now()
                deliver_at = now + float(delay_s)
                item = {
                    "id": uuid.uuid4().hex,
                    "kind": "channel",
                    "target": env["target"],
                    "source": env["source"],
                    "description": description,
                    "timeout_s": timeout_s,
                    "channel": tgt["channel"],
                    "account": tgt["account"],
                    "peer": tgt["peer"],
                    "message": message,
                    "delay_s": float(delay_s),
                    "created_at": now,
                    "deliver_at": deliver_at,
                }
                return self._schedule_mailbox_delivery(item, delay_s, env["target"], deliver_at)
            self._ensure_channel_runtime()
            now = time.time()
            job_id = uuid.uuid4().hex
            request = {
                "id": job_id,
                "kind": "channel",
                "stage": "queued",
                "source": env["source"],
                "target": env["target"],
                "description": description,
                "timeout_s": timeout_s,
                "expect": None,
                "channel": tgt["channel"],
                "account": tgt["account"],
                "peer": tgt["peer"],
                "message": message,
                "created_at": now,
                "deadline_at": now + float(timeout_s) if timeout_s is not None else None,
            }
            self._add_pending(request)
            if timeout_s is not None:
                self._ensure_runtime_clock()
            return {
                "queued": True,
                "accepted": True,
                "delivered": "channel",
                "target": env["target"],
                "id": job_id,
            }
        if cfg.read_agent_record(self.home, tgt["id"]) is None:
            raise ValueError(f"unknown target agent: {tgt['id']}")
        delivery: dict[str, Any] = {
            "source": env["source"],
            "target": env["target"],
            "delivery": env["delivery"],
            "description": description,
        }
        if timeout_s is not None:
            delivery["timeout_s"] = timeout_s
        if env.get("message") is not None:
            delivery["message"] = env["message"]
        if env.get("attachment") is not None:
            delivery["attachment"] = env["attachment"]
        if env.get("expect") is not None:
            delivery["expect"] = env["expect"]
        if delay_s is not None:
            now = cfg.now()
            deliver_at = now + float(delay_s)
            item = {
                "id": uuid.uuid4().hex,
                "kind": "agent",
                "target": env["target"],
                "target_id": tgt["id"],
                "source": env["source"],
                "description": description,
                "timeout_s": timeout_s,
                "delivery": delivery,
                "delay_s": float(delay_s),
                "created_at": now,
                "deliver_at": deliver_at,
            }
            return self._schedule_mailbox_delivery(item, delay_s, env["target"], deliver_at)
        self._match_reply(env["source"], env["target"], env.get("message"))
        now = time.time()
        request = self._agent_request(tgt["id"], delivery, now)
        if request is not None and timeout_s is not None:
            self._ensure_runtime_clock()
        delivery_id = self.enqueue_agent(tgt["id"], delivery, request=request)
        return {"delivered": "agent", "agent": tgt["id"], "id": delivery_id}

    @_serialized
    def receive_external(
        self,
        channel: str,
        account: str,
        peer: str | None = None,
        text: str | None = None,
        message: Any = None,
        attachment: Any = None,
        expect: Any = None,
        delivery: str | None = None,
    ) -> dict[str, Any]:
        channel = str(channel or "").strip()
        account = str(account or "").strip()
        if not channel or not account:
            raise ValueError("channel and account are required")
        if delivery is None:
            delivery = local_channel.DEFAULT_DELIVERY if channel == "local" else "queue"
        delivery = str(delivery)
        if delivery not in messages.DELIVERIES:
            raise ValueError(f"delivery must be one of {', '.join(messages.DELIVERIES)}")
        if message is not None:
            body = message if isinstance(message, dict) else {"raw": message}
        else:
            body = {"text": "" if text is None else str(text)}
        if attachment is not None and not isinstance(attachment, dict):
            raise ValueError("attachment must be a map (key-value object), not a JSON string or list")
        if expect is not None:
            messages.validate_expect(expect)
        self._ensure_channel_runtime()
        chat = cfg.find_chat(self.home, channel, account)
        was_bound = chat is not None
        if channel == "local":
            if chat is None:
                chat = self.create_chat(channel, account)
            local_channel.archive(self.home, chat["id"], account, peer, delivery, body)
        source = messages.channel_address(channel, account, peer)
        result: dict[str, Any] | None = None
        if chat is not None:
            envelope: dict[str, Any] = {
                "source": source,
                "target": f"agent:{chat['id']}",
                "description": f"inbound message from {source}",
                "message": body,
                "delivery": delivery,
            }
            if attachment is not None:
                envelope["attachment"] = attachment
            if expect is not None:
                envelope["expect"] = expect
            result = self.send(envelope)
        matched = self._match_channel_expects(
            channel, account, peer, body, bound=was_bound
        )
        if chat is None:
            if matched:
                return {
                    "delivered": "notice",
                    "matched": True,
                    "matched_expects": [entry.get("id") for entry in matched],
                    "source": source,
                }
            raise ValueError(
                f"no Chat is bound to channel {channel} account {account}; "
                f"create one with `multi-freehand agent create chat --channel {channel} --account {account}`"
            )
        response = {**(result or {}), "chat": chat["id"], "source": source}
        if matched:
            response["matched_expects"] = [entry.get("id") for entry in matched]
        return response

    def status(self) -> list[dict[str, Any]]:
        agents: list[dict[str, Any]] = []
        for record in self.records():
            worker = self._workers.get(str(record["id"]))
            agents.append(
                {
                    **record,
                    "busy": bool(worker and worker.is_busy()),
                    "pending": self.pending_agent_count(str(record["id"])),
                }
            )
        return agents
