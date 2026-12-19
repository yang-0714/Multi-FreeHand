"""Router agent mailboxes and the delayed-delivery queue."""

from __future__ import annotations

import threading
import uuid
from pathlib import Path
from typing import Any

from . import config as cfg


class MailboxRuntime:
    """Persisted per-agent delivery queues plus Router delayed deliveries."""

    def __init__(self, home: Path | str) -> None:
        self.home = Path(home)
        self._cond = threading.Condition(threading.RLock())
        self._mailboxes: dict[str, list[dict[str, Any]]] = {}
        self._delayed: dict[str, dict[str, Any]] = {}
        self._ready = False

    def _active_path(self) -> Path:
        return self.home / "runtime" / "agent-mailboxes.json"

    def _delayed_path(self) -> Path:
        return self.home / "runtime" / "scheduled-messages.json"

    def _events_path(self) -> Path:
        return self.home / "runtime" / "scheduled-events.jsonl"

    def ensure_ready(self) -> None:
        with self._cond:
            if self._ready:
                return
            self._ready = True
            data = cfg.read_json(self._active_path(), {})
            if isinstance(data, dict):
                mailboxes = data.get("mailboxes")
                if isinstance(mailboxes, dict):
                    for agent_id, items in mailboxes.items():
                        if not isinstance(agent_id, str) or not isinstance(items, list):
                            continue
                        cleaned = [dict(item) for item in items if isinstance(item, dict)]
                        if cleaned:
                            self._mailboxes[agent_id] = cleaned
            delayed = cfg.read_json(self._delayed_path(), {})
            items = delayed.get("delayed") if isinstance(delayed, dict) else None
            if isinstance(items, list):
                for item in items:
                    if (
                        isinstance(item, dict)
                        and isinstance(item.get("id"), str)
                        and item.get("kind") in ("agent", "channel")
                        and isinstance(item.get("deliver_at"), (int, float))
                        and not isinstance(item.get("deliver_at"), bool)
                    ):
                        self._delayed[item["id"]] = dict(item)

    def _save_active_locked(self) -> None:
        cfg.write_json(
            self._active_path(),
            {
                "version": 1,
                "mailboxes": {
                    agent_id: items
                    for agent_id, items in self._mailboxes.items()
                    if items
                },
            },
        )

    def _save_delayed_locked(self) -> None:
        cfg.write_json(
            self._delayed_path(),
            {"version": 1, "delayed": list(self._delayed.values())},
        )

    def log_delayed(self, **fields: Any) -> None:
        try:
            cfg.append_jsonl(self._events_path(), {"ts": cfg.now(), **fields})
        except OSError:
            pass

    # ---- active agent mailboxes ------------------------------------------------------------------------------------ #
    def enqueue(self, agent_id: str, delivery: dict[str, Any]) -> str:
        self.ensure_ready()
        item = dict(delivery)
        item.setdefault("id", uuid.uuid4().hex)
        item.setdefault("created_at", cfg.now())
        with self._cond:
            self._mailboxes.setdefault(agent_id, []).append(item)
            self._save_active_locked()
        return str(item["id"])

    def cancel_delivery(self, agent_id: str, delivery_id: str) -> bool:
        self.ensure_ready()
        removed = False
        with self._cond:
            items = self._mailboxes.get(agent_id)
            if not items:
                return False
            kept = [
                delivery
                for delivery in items
                if not (
                    isinstance(delivery, dict)
                    and str(delivery.get("id") or "") == str(delivery_id)
                )
            ]
            if len(kept) != len(items):
                removed = True
                if kept:
                    self._mailboxes[agent_id] = kept
                else:
                    self._mailboxes.pop(agent_id, None)
                self._save_active_locked()
        return removed

    def has_pending(self, agent_id: str) -> bool:
        self.ensure_ready()
        with self._cond:
            return any(
                isinstance(delivery, dict)
                for delivery in self._mailboxes.get(agent_id, [])
            )

    def take_pending(
        self,
        agent_id: str,
        deliveries: tuple[str, ...] | None = None,
    ) -> list[dict[str, Any]]:
        self.ensure_ready()
        with self._cond:
            items = self._mailboxes.get(agent_id, [])
            if not items:
                return []
            taken: list[dict[str, Any]] = []
            kept: list[dict[str, Any]] = []
            for delivery in items:
                if not isinstance(delivery, dict):
                    continue
                if deliveries is not None and delivery.get("delivery") not in deliveries:
                    kept.append(delivery)
                    continue
                taken.append(delivery)
            if taken:
                if kept:
                    self._mailboxes[agent_id] = kept
                else:
                    self._mailboxes.pop(agent_id, None)
                self._save_active_locked()
        return taken

    def pending_count(self, agent_id: str) -> int:
        self.ensure_ready()
        with self._cond:
            return len(self._mailboxes.get(agent_id, []))

    def involves(self, agent_id: str) -> bool:
        self.ensure_ready()
        address = f"agent:{agent_id}"
        with self._cond:
            return (bool(self._mailboxes.get(agent_id)) or
                    any(item.get("source") == address for items in self._mailboxes.values() for item in items) or
                    any(address in (item.get("source"), item.get("target")) for item in self._delayed.values()))

    def take_unreminded(self, agent_id: str) -> dict[str, int]:
        """Atomically mark every not-yet-reminded remind delivery as reminded.

        Returns the remind-delivery queue depth and how many remind deliveries were unreminded before
        this call. Deliveries with a different delivery mode do not surface a real-time pending hint.
        The reminder marker rides along on each delivery and disappears when the delivery is taken or
        cancelled, so no turn-level counter is needed and timeouts/cancellations cannot mask later arrivals.
        """
        self.ensure_ready()
        with self._cond:
            items = self._mailboxes.get(agent_id, [])
            total = 0
            unreminded = 0
            for delivery in items:
                if not isinstance(delivery, dict) or delivery.get("delivery") != "remind":
                    continue
                total += 1
                if delivery.get("reminded") is True:
                    continue
                delivery["reminded"] = True
                unreminded += 1
            if unreminded:
                self._save_active_locked()
            return {"total": total, "unreminded": unreminded}

    def remove_agent(self, agent_id: str) -> None:
        self.ensure_ready()
        address = f"agent:{agent_id}"
        with self._cond:
            changed = self._mailboxes.pop(agent_id, None) is not None
            for other_id, items in list(self._mailboxes.items()):
                kept = [
                    delivery
                    for delivery in items
                    if not (
                        isinstance(delivery, dict)
                        and str(delivery.get("source") or "") == address
                    )
                ]
                if len(kept) == len(items):
                    continue
                changed = True
                if kept:
                    self._mailboxes[other_id] = kept
                else:
                    self._mailboxes.pop(other_id, None)
            if changed:
                self._save_active_locked()
            removed_delayed = False
            for item_id, item in list(self._delayed.items()):
                if (
                    item.get("target_id") == agent_id
                    or item.get("target") == address
                    or item.get("source") == address
                ):
                    self._delayed.pop(item_id, None)
                    removed_delayed = True
            if removed_delayed:
                self._save_delayed_locked()

    # ---- delayed deliveries ---------------------------------------------------------------------------------------- #
    def schedule_delayed(self, item: dict[str, Any]) -> None:
        self.ensure_ready()
        with self._cond:
            self._delayed[str(item["id"])] = dict(item)
            self._save_delayed_locked()

    def take_due_delayed(self, now: float) -> list[dict[str, Any]]:
        self.ensure_ready()
        with self._cond:
            due = [
                dict(item)
                for item in self._delayed.values()
                if float(item.get("deliver_at", 0.0)) <= now
            ]
            if due:
                for item in due:
                    self._delayed.pop(str(item["id"]), None)
                self._save_delayed_locked()
        return due
