"""Per-agent worker: pulls Router deliveries, FreeHand turns, message/fork tools, attachment/expect."""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any

from . import config as cfg, credentials, messages, plugins, prompts, providers
from .agent import Agent as FreeHandAgent, DEFAULT_CONFIG as AGENT_DEFAULT_CONFIG, FORK_CHAT_ONLY_ERROR, item_text

REPO_ROOT = Path(__file__).resolve().parents[2]

# Appended as a harness note before the next model step while a Chat turn is still running and new remind-delivery messages are queued.
PENDING_MESSAGE_NOTE = "Unread messages are queued for the next turn."


def default_agent_factory(root: Path, agent_id: str) -> Any:
    return FreeHandAgent(root)


class Worker:
    def __init__(self, router: Any, record: dict[str, Any]) -> None:
        self.router = router
        self.home: Path = router.home
        self.record = record
        self.id = str(record["id"])
        self.address = f"agent:{self.id}"
        self._cond = threading.Condition(threading.RLock())
        self._maintenance_lock = threading.Lock()
        self._busy = False
        self._stop = False
        self._thread: threading.Thread | None = None
        self._agent: Any = None
        self._turn_id = 0
        self._turn_delivery_ids: list[str] = []
        self._local_conversations: dict[str, set[str]] = {}
        self._pending_notes: list[str] = []
        self._prefix_file_lengths: dict[Path, int] = {}

    # ---- lifecycle / deliveries ------------------------------------------------------------------------------------ #
    def start(self) -> None:
        with self._cond:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop = False
            self._thread = threading.Thread(
                target=self._loop, name=f"multi-freehand-worker-{self.id}", daemon=True
            )
            self._thread.start()

    def stop(self) -> None:
        with self._cond:
            self._stop = True
            self._cond.notify_all()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def wake(self) -> None:
        with self._cond:
            self._cond.notify_all()

    def queue_note(self, text: str) -> None:
        note = text.strip()
        if not note:
            return
        if not note.startswith("[harness] "):
            note = "[harness] " + note
        with self._cond:
            self._pending_notes.append(note)
            self._cond.notify_all()

    def _drain_pending_notes(self) -> list[str]:
        with self._cond:
            notes = self._pending_notes
            self._pending_notes = []
            return notes

    def _task_failure_note(self, status: str, summary: str) -> str:
        title = " ".join(str(self.record.get("title") or "").split())
        label = f"Task {self.id}" + (f' "{title}"' if title else "")
        detail = " ".join(str(summary or "").split())
        if len(detail) > 1200:
            detail = detail[:1197] + "..."
        if detail and not detail.endswith((".", "!", "?")):
            detail += "."
        note = f"{label} ended with status={status}."
        if detail:
            note += f" {detail}"
        return note + " Check the Task's result and logs before deciding next steps."

    def _notify_task_failure(self, status: str, summary: str) -> None:
        # Notify when a Task turn ends with a model-call error or reaches max_turns.
        if self.record.get("kind") != "task" or status not in ("error", "stopped_max_turns"):
            return
        delegator = self.record.get("delegator") or self.record.get("created_by")
        if not isinstance(delegator, str) or not delegator.startswith("agent:"):
            return
        chat_id = delegator[len("agent:"):]
        chat = cfg.read_agent_record(self.home, chat_id)
        if not chat or chat.get("kind") != "chat":
            return
        try:
            self.router.worker_for(chat_id).queue_note(self._task_failure_note(status, summary))
        except Exception as exc:  # noqa: BLE001
            self._event("error", error=f"task failure note failed: {exc.__class__.__name__}: {exc}")

    def wait_idle(self, timeout: float | None = None) -> bool:
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._cond:
            while self._busy or self._pending_notes or self.router.agent_has_pending(self.id):
                if self._stop:
                    return False
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    return False
                self._cond.wait(remaining)
            return True

    def is_busy(self) -> bool:
        with self._cond:
            return self._busy

    def run_guarded(self, action: Any) -> bool:
        if not self._maintenance_lock.acquire(blocking=False):
            return False
        try:
            with self._cond:
                if self._busy or self._stop or self._pending_notes:
                    return False
            if (
                self.router.agent_has_pending(self.id)
                or cfg.running_path(self.home, self.id).exists()
            ):
                return False
            action()
            return True
        finally:
            self._maintenance_lock.release()

    def merge_idle(self) -> bool:
        with self._cond:
            return not self._busy and not self._pending_notes

    def _event(self, kind: str, **fields: Any) -> None:
        cfg.append_jsonl(
            cfg.events_path(self.home, self.id),
            {"ts": cfg.now(), "agent": self.address, "kind": kind, **fields},
        )

    def _observe(self, kind: str, data: dict[str, Any]) -> None:
        if kind == "tool_start":
            self._event("tool_start", tool=data.get("name"))
        elif kind == "tool_end":
            self._event("tool_end", tool=data.get("name"), result=str(data.get("result"))[:1000])

    def _loop(self) -> None:
        while True:
            with self._cond:
                while (
                    not self._stop
                    and not self._pending_notes
                    and not self.router.agent_has_pending(self.id)
                ):
                    self._cond.wait()
                if self._stop:
                    return
                self._busy = True
            batch = self.router.take_agent_pending(self.id)
            if not batch:
                with self._cond:
                    has_notes = bool(self._pending_notes)
                if not has_notes:
                    with self._cond:
                        self._busy = False
                        self._cond.notify_all()
                    continue
            try:
                with self._maintenance_lock:
                    self._run_turn(batch)
            except Exception as exc:  # noqa: BLE001
                self._event("error", error=f"{exc.__class__.__name__}: {exc}")
            finally:
                with self._cond:
                    self._busy = False
                    self._cond.notify_all()

    # ---- one turn -------------------------------------------------------------------------------------------------- #
    def _bash_env(self) -> dict[str, str]:
        existing_path = os.environ.get("PATH", "")
        existing_pythonpath = os.environ.get("PYTHONPATH", "")
        env = {
            "MULTI_FREEHAND_HOME": str(self.home),
            "MULTI_FREEHAND_AGENT": self.address,
            "MULTI_FREEHAND_PLUGINS": str(REPO_ROOT / "plugins"),
            "PATH": str(self.home / "bin") + ((os.pathsep + existing_path) if existing_path else ""),
            "PYTHONPATH": str(REPO_ROOT)
            + ((os.pathsep + existing_pythonpath) if existing_pythonpath else ""),
        }
        if self.router.url:
            env["MULTI_FREEHAND_URL"] = str(self.router.url)
        if self.record.get("kind") == "chat":
            channel = self.record.get("channel")
            account = self.record.get("account")
            if isinstance(channel, str) and channel:
                env["MULTI_FREEHAND_CHANNEL"] = channel
            if account is not None:
                env["MULTI_FREEHAND_ACCOUNT"] = str(account)
        return env

    def _model_adapter_name(self) -> str | None:
        name = cfg.read_config(self.home).get("model_adapter")
        return str(name).strip() if isinstance(name, str) and name.strip() else None

    def _run_turn(self, batch: list[dict[str, Any]]) -> None:
        self._turn_id += 1
        self._prefix_file_lengths = {}
        inputs = []
        for delivery in batch:
            if not isinstance(delivery, dict):
                continue
            entry: dict[str, Any] = {
                "id": delivery.get("id"),
                "source": delivery.get("source"),
                "delivery": delivery.get("delivery", "queue"),
                "created_at": delivery.get("created_at"),
                "message": delivery.get("message"),
                "attachment": delivery.get("attachment"),
                "expect": delivery.get("expect"),
            }
            if delivery.get("description") is not None:
                entry["description"] = delivery.get("description")
            if delivery.get("timeout_s") is not None:
                entry["timeout_s"] = delivery.get("timeout_s")
            inputs.append(entry)
        self._event("turn_start", turn=self._turn_id, deliveries=len(batch), inputs=inputs)
        session_root = cfg.session_dir(self.home, self.id)
        session_root.mkdir(parents=True, exist_ok=True)
        cfg.ensure_session_config(self.home, session_root, self.id)
        prompt_path = prompts.write_system_prompt(self.home)
        self._turn_delivery_ids = []
        self._local_conversations.clear()

        marker = cfg.running_path(self.home, self.id)
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(
            json.dumps({"turn": self._turn_id, "pid": os.getpid()}),
            encoding="utf-8",
        )
        agent = None
        try:
            try:
                credentials.load_credentials(self.home)
                agent = self.router.new_agent(session_root, self.id)
                agent.transcript_path = cfg.transcript_path(self.home, self.id)
                agent.prompt_path = prompt_path
                agent.bash_env = self._bash_env()
                agent.workdir = self.home
                agent.instance_home = self.home
                agent.tool_handlers = {"message": self._tool_message, "fork": self._tool_fork, "merge": self._tool_merge}
                self._last_merge_hint = ""
                agent.before_step = self._before_step
                agent.before_turn_end = self._before_turn_end
                agent.turn_expect_pending = self._expect_pending
                def _refresh_config(agent_ref: Any = agent) -> None:
                    cfg.ensure_session_config(self.home, session_root, self.id)
                    agent_ref.load_config()
                agent.refresh_config = _refresh_config
                agent.log_to_stderr = False
                agent.observer = self._observe
                adapter_name = self._model_adapter_name()
                if adapter_name:
                    agent.model_adapter = (
                        lambda request, name=adapter_name: plugins.adapt_model_request(self.home, name, request)
                    )
                agent.start()
                self._agent = agent
                self._drop_stale_ephemeral_items(agent)
                # Deliveries come before the turn-scoped prefix/notes so the persistent conversation prefix is
                # identical to previous turns and to a forked Task's snapshot, keeping prompt caches reusable.
                agent.turn_blocks = []
                for delivery in batch:
                    if isinstance(delivery, dict):
                        self._append_delivery(agent, delivery)
                prefix = prompts.turn_prefix(
                    self.home, self.record, loaded_files=self._prefix_file_lengths,
                )
                agent.append_turn_prefix(
                    "[harness] turn prefix\n\n" + "\n\n".join(filter(None, (prefix, self._prefix_files_note())))
                )
                agent.save_transcript()
                status, summary = agent.run_turn(interactive=True)
            except BaseException:
                if agent is not None:
                    try:
                        self._after_turn(agent, "error", "")
                    except Exception as exc:  # noqa: BLE001
                        self._event("error", error=f"turn cleanup failed: {exc.__class__.__name__}: {exc}")
                raise
            self._after_turn(agent, status, summary)
            self._event("turn_end", turn=self._turn_id, status=status, summary=str(summary)[:2000])
            self._notify_task_failure(status, summary)
        finally:
            self._agent = None
            try:
                marker.unlink(missing_ok=True)
            except OSError:
                pass

    @staticmethod
    def _is_stale_ephemeral_item(item: Any) -> bool:
        text = item_text(item)
        return (
            text.startswith("[attachment from ")
            and "- visible only during this turn]" in text
        ) or (
            text.startswith("[expect from ")
            and "reply to this source with the message tool before ending this turn]" in text
        )

    def _drop_stale_ephemeral_items(self, agent: Any) -> None:
        trimmed = False
        for index, item in enumerate(list(agent.items)):
            text = item_text(item)
            plain = messages.strip_turn_sections(text)
            if plain != text:
                agent.items[index] = agent.provider.user([{"type": "input_text", "text": plain}])
                trimmed = True
        if trimmed:
            agent.save_transcript()
        agent.remove_items(self._is_stale_ephemeral_item)

    def _append_delivery(self, agent: Any, delivery: dict[str, Any]) -> None:
        source = delivery.get("source")
        body = delivery.get("message")
        if isinstance(source, str) and source.startswith("channel:") and isinstance(body, dict):
            text = body.get("text")
            if isinstance(text, str) and text.strip():
                cid = body.get("conversation_id")
                peer = (source, cid if isinstance(cid, str) else "")
                agent.incoming_situations.setdefault(peer, []).append(text.strip())
        if isinstance(source, str) and source.startswith("channel:local:") and isinstance(body, dict):
            cid = body.get("conversation_id")
            if isinstance(cid, str) and cid:
                self._local_conversations.setdefault(source, set()).add(cid)
        delivery_id = delivery.get("id")
        if isinstance(delivery_id, str) and delivery_id:
            self._turn_delivery_ids.append(delivery_id)
        plain_text = messages.render_message_text(delivery)
        extra = messages.render_turn_sections(delivery)
        if extra:
            combined = agent.provider.user([{"type": "input_text", "text": f"{plain_text}\n\n{extra}"}])
            persistent = agent.provider.user([{"type": "input_text", "text": plain_text}])
            agent.append_turn_message(
                combined,
                persistent,
                delivery_id if isinstance(delivery_id, str) else "",
            )
        else:
            agent.append_step_input(
                agent.provider.user([{"type": "input_text", "text": plain_text}]),
            )

    def _prefix_files_note(self) -> str:
        # Measure the same content as the prefix, even if files change during the turn.
        oversized = [
            f"- `{path}`: {chars} characters"
            for path, chars in self._prefix_file_lengths.items() if chars > 2048
        ]
        if not oversized:
            return ""
        return "Prefix files loaded this turn exceed 2,048 characters each:\n" + "\n".join(oversized)

    def _pending_message_note(self) -> str:
        """One-shot note per newly queued remind delivery while a Chat turn is running; the Router owns ack state."""
        if self.record.get("kind") != "chat":
            return ""
        if self.router.take_unreminded_deliveries(self.id)["unreminded"] <= 0:
            return ""
        return PENDING_MESSAGE_NOTE

    def _tool_message(self, args: dict[str, Any], k: int) -> str:
        source = args.get("source")
        if source != self.address:
            return f"message: source must be your own address {self.address}; nothing was sent"
        target, body = args.get("target"), args.get("message")
        if isinstance(target, str) and isinstance(body, dict) and not body.get("conversation_id"):
            cids = self._local_conversations.get(target)
            if cids:
                if len(cids) > 1:
                    return "message: multiple local conversations; specify the inbound conversation_id"
                args = {**args, "message": {**body, "conversation_id": next(iter(cids))}}
        checks = getattr(self._agent, "learned_reply_checks", {})
        peer = None
        if isinstance(target, str) and isinstance(body, dict) and isinstance(body.get("text"), str):
            cid = args["message"].get("conversation_id")
            peer = (target, cid if isinstance(cid, str) else "")
        if peer in checks and (checks[peer] is None or checks[peer] == self._agent._trace_step):
            checks[peer] = self._agent._trace_step
            return ("Draft only; nothing was sent. Before delivering it, test your main recommendation on a concrete "
                    "example against what this user asked to preserve, using the recalled condition. Does the first "
                    "recommendation silently relax that condition? If so, lead with a compatible action or ask what "
                    "may change. Apply current rules as stated; do not invent exceptions or treat a completed change "
                    "as another prerequisite. Preserve required field values and verbatim quotes. Do not claim an external update "
                    "unless it succeeded. Send only the requested result using message.")
        try:
            result = self.router.send(args, caller=self.address)
        except Exception as exc:  # noqa: BLE001
            return f"message: {exc}"
        if result.get("ok", True):
            checks.pop(peer, None)
        return json.dumps({"ok": True, **result}, ensure_ascii=False)

    def _fork_snapshot(self, agent: Any, boundary: int) -> list[dict[str, Any]]:
        """Chat items up to the branch point with turn-scoped Chat context stripped."""
        ephemeral_texts: set[str] = set()
        persistent_by_text: dict[str, dict[str, Any]] = {}
        for block in agent.turn_blocks:
            text = str(block.get("text") or "")
            if not text:
                continue
            persistent = block.get("persistent_item")
            if isinstance(persistent, dict):
                persistent_by_text[text] = persistent
            else:
                ephemeral_texts.add(text)
        ephemeral_ids = {id(item) for item in agent._ephemeral_note_items}
        kept: list[dict[str, Any]] = []
        for item in agent.items[:boundary]:
            if not isinstance(item, dict):
                continue
            if id(item) in ephemeral_ids:
                continue
            text = item_text(item)
            if text in persistent_by_text:
                kept.append(persistent_by_text[text])
                continue
            if text in ephemeral_texts:
                continue
            if text.startswith("[harness] "):
                continue
            if self._is_stale_ephemeral_item(item):
                continue
            kept.append(item)
        return kept

    def _tool_merge(self, args: dict[str, Any], k: int) -> str:
        if self.record.get("kind") != "chat":
            return "merge: only Chat agents can call merge; nothing was archived or marked for archive"
        description = args.get("description")
        if not isinstance(description, str) or not description.strip():
            return "merge: description is required and must be a non-empty string; nothing was archived or marked for archive"
        return json.dumps(self.router.merge_task(self.address, args["task_id"]), ensure_ascii=False)

    def _tool_fork(self, args: dict[str, Any], k: int) -> str:
        if self.record.get("kind") != "chat":
            return FORK_CHAT_ONLY_ERROR
        agent = self._agent
        if agent is None:
            return "fork: no active turn; nothing was created"
        steps_back = args.get("steps_back")
        if isinstance(steps_back, bool) or not isinstance(steps_back, int) or steps_back < 1:
            return "fork: steps_back must be an integer >= 1; nothing was created"
        title = args.get("title")
        description = args.get("description")
        if not isinstance(title, str) or not title.strip():
            return "fork: title is required and must be a non-empty string; nothing was created"
        if not isinstance(description, str) or not description.strip():
            return "fork: description is required and must be a non-empty string; nothing was created"
        try:
            boundary = agent.branch_point_index(steps_back)
        except ValueError as exc:
            return f"fork: {exc}; nothing was created"
        snapshot = self._fork_snapshot(agent, boundary)
        try:
            record = self.router.create_task(
                self.address,
                title=title.strip(),
                description=description.strip(),
                transcript_items=snapshot,
            )
            self._inherit_fork_cache(agent, record)
        except Exception as exc:  # noqa: BLE001
            return f"fork: {exc}; nothing was created"
        return json.dumps(
            {
                "ok": True,
                "agent": f"agent:{record['id']}",
                "id": record["id"],
                "title": record.get("title"),
                "steps_back": steps_back,
                "items": len(snapshot),
            },
            ensure_ascii=False,
        )

    def _inherit_fork_cache(self, agent: Any, record: dict[str, Any]) -> None:
        """Let a forked Task share its parent Chat's prompt-cache shard when both resolve to the same deployment."""
        parent_cfg = getattr(agent, "cfg", None)
        parent_cfg = parent_cfg if isinstance(parent_cfg, dict) else {}
        parent_model = str(parent_cfg.get("model") or "")
        if not parent_model:
            return
        home_config = cfg.read_config(self.home)
        child_model = str(cfg.agent_runtime_settings(self.home, str(record["id"]), record).get("model") or "")
        if not child_model:
            return
        child_cfg = dict(AGENT_DEFAULT_CONFIG)
        child_cfg.update(home_config)
        child_cfg["model"] = child_model
        for key in ("provider", "api_base", "auth", "model_adapter"):
            if parent_cfg.get(key) != child_cfg.get(key):
                return
        child_target = providers.deployment(child_model, child_cfg.get("accounts"))
        parent_target = providers.deployment(parent_model, parent_cfg.get("accounts"))
        if parent_target != child_target:
            return
        cache_id = providers.cache_session_id(agent)
        if not cache_id:
            return
        meta_path = cfg.session_dir(self.home, str(record["id"])) / ".state" / "meta.json"
        meta = cfg.read_json(meta_path, {})
        if not isinstance(meta, dict):
            meta = {"turn": 0, "status": "idle", "finish_summary": None, "step_boundaries": []}
        meta["cache_session_id"] = cache_id
        meta["cache_model"] = child_target
        cfg.write_json(meta_path, meta)

    def _before_step(self, agent: Any) -> None:
        if self.record["kind"] == "chat":
            hint = self.router.merge_hint(self.id)
            if hint and hint != getattr(self, "_last_merge_hint", ""):
                agent.notes.append("[harness] " + hint)
            self._last_merge_hint = hint
            pending_note = self._pending_message_note()
            if pending_note:
                agent.notes.append("[harness] " + pending_note)
        pending = self.router.take_agent_pending(self.id, ("steer",))
        if pending:
            for delivery in pending:
                self._append_delivery(agent, delivery)
            agent.save_transcript()
        for note in self._drain_pending_notes():
            agent.notes.append(note)

    def _expect_pending(self, delivery_id: str) -> bool:
        return self.router.turn_expect_count(self.id, [delivery_id]) > 0

    def _before_turn_end(self, agent: Any, reply: str) -> str | None:
        if any(step is not None for step in getattr(agent, "learned_reply_checks", {}).values()):
            return "[harness] Your draft has not been delivered. Send your checked reply to the original conversation before finishing."
        missing = {peer for peer in getattr(agent, "learned_reply_checks", {})
                   if peer[0].startswith("channel:local:") and peer[1]} - getattr(agent, "unanswered_reminders", set())
        if missing:
            agent.unanswered_reminders.update(missing)
            return ("[harness] No text reply was delivered to these incoming local conversations: "
                    + json.dumps(sorted(missing), ensure_ascii=False)
                    + ". If a result was requested, send it there before finishing. If no reply was requested, finish silently.")
        pending = self.router.turn_pending_expects(self.id, self._turn_delivery_ids)
        if not pending:
            return None
        self._event("expect_gate", deliveries=len(self._turn_delivery_ids))
        return messages.expect_reminder(pending)

    def _after_turn(self, agent: Any, status: str, summary: str) -> None:
        try:
            remove_texts: set[str] = set()
            persistent_by_text: dict[str, dict[str, Any]] = {}
            for block in agent.turn_blocks:
                text = str(block.get("text") or "")
                if not text:
                    continue
                persistent = block.get("persistent_item")
                if isinstance(persistent, dict):
                    persistent_by_text[text] = persistent
                else:
                    remove_texts.add(text)
            replaced = False
            if persistent_by_text:
                for index, item in enumerate(agent.items):
                    replacement = persistent_by_text.get(item_text(item))
                    if replacement is not None:
                        agent.items[index] = replacement
                        replaced = True
            removed = agent.remove_items(lambda item: item_text(item) in remove_texts) if remove_texts else False
            if replaced and not removed:
                agent.save_transcript()
                agent.save_meta()
        finally:
            self._turn_delivery_ids = []
            agent.turn_blocks = []
