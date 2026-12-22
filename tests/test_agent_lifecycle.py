import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from multi_freehand.runtime import config as cfg, plugins, calltrace
from multi_freehand.runtime.router import ModelUsageTracker, Router


class LifecycleTests(unittest.TestCase):
    def test_state_and_editable_roots_share_lifecycle(self):
        chat = self.router.create_chat("local", "main")
        task = self.router.create_task("agent:" + chat["id"], transcript_items=[])
        editable = self.home / "agents" / task["id"]
        state = self.home / "states" / task["id"]
        self.assertTrue((editable / "transcript.json").is_file())
        self.assertTrue((state / "record.json").is_file())
        self.assertFalse((editable / "state").exists())
        shared = cfg.shared_current_path(self.home)
        cfg.write_text(shared, "Shared state survives agent deletion.")
        self.router.delete_agent(task["id"])
        self.assertFalse(state.exists())
        self.assertFalse(editable.exists())
        self.router.delete_agent(chat["id"])
        self.assertEqual(shared.read_text(), "Shared state survives agent deletion.")

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.router = Router(self.home)
        self.addCleanup(self.router.close)

    def test_migrate_layout(self):
        old = self.home / "skills" / "t"
        cfg.write_json(self.home / "agents/t/record.json", {"id": "t", "kind": "task"})
        cfg.write_text(old / "AGENT.md", "notes")
        cfg.write_text(old / "SKILL.md", "skill")
        cfg.write_text(old / "nested/SKILL.md", "nested skill")
        cfg.write_text(self.home / "agents/t/.session.trace/blobs.jsonl", "blob")
        cfg.write_text(self.home / "agents/t/session/transcript.json", "history")
        cfg.write_text(old / "lark/recent-sends.json", "recent")
        from multi_freehand.runtime.migration import migrate_layout
        migrate_layout(self.home)
        migrate_layout(self.home)
        self.assertEqual((self.home / "agents/t/current.md").read_text(), "notes")
        self.assertEqual((self.home / "agents/t/transcript.json").read_text(), "history")
        self.assertEqual((self.home / "states/t/recent-sends.json").read_text(), "recent")
        self.assertFalse((self.home / "agents/t/record.json").exists())
        self.assertEqual((cfg.skill_dir(self.home, "t") / "initial/SKILL.md").read_text(), "skill")
        self.assertEqual((cfg.skill_dir(self.home, "t") / "nested/SKILL.md").read_text(), "nested skill")
        self.assertEqual((calltrace.trace_dir(cfg.session_dir(self.home, "t")) / "blobs.jsonl").read_text(), "blob")

    def test_completion_threshold_archive_and_ownership(self):
        chat = self.router.create_chat("local", "main")
        actor = "agent:" + chat["id"]
        for n in range(34):
            t = self.router.create_task(actor, task_id=f"task-{n}")
            cfg.append_jsonl(cfg.events_path(self.home, t["id"]), {"kind": "turn_end", "status": "replied", "ts": 100 - n})
        cfg.write_text(cfg.running_path(self.home, "task-32"), "active")
        cfg.write_text(cfg.running_path(self.home, "task-33"), "active")
        self.assertFalse(self.router.merge_hint(chat["id"]))
        cfg.running_path(self.home, "task-32").unlink()
        self.assertIn("task-32", self.router.merge_hint(chat["id"]))
        from multi_freehand.runtime.worker import Worker
        worker = Worker(self.router, chat)
        step = SimpleNamespace(notes=[])
        worker._before_step(step)
        worker._before_step(step)
        self.assertEqual(len(step.notes), 1)
        self.assertIn("task-32", step.notes[0])
        with self.assertRaises((ValueError, PermissionError)):
            self.router.merge_task("agent:other", "task-32")
        cfg.append_jsonl(cfg.session_dir(self.home, "task-32") / "log/journal.jsonl",
                         {"kind": "model_call", "cost_usd": 0.25, "ts": 100})
        before = self.router._usage_tracker.refresh(100_000)
        with patch("shutil.copy2", side_effect=OSError):
            with self.assertRaises(OSError):
                self.router.merge_task(actor, "task-32")
        self.assertTrue(cfg.record_path(self.home, "task-32").exists())
        archive = Path(self.router.merge_task(actor, "task-32")["archive"])
        self.assertEqual({p.name for p in archive.iterdir()}, {"record.json", "events.jsonl"})
        self.assertFalse(cfg.agent_dir(self.home, "task-32").exists())
        self.assertFalse(self.router.merge_hint(chat["id"]))
        self.assertEqual(before, (0.25, 0.25, True))
        self.assertEqual(ModelUsageTracker(self.home).refresh(100_000), before)
        self.assertEqual(self.router._usage_tracker.refresh(100_000), before)

    def test_archived_unknown_cost_only_marks_its_own_day(self):
        chat = self.router.create_chat("local", "main")
        actor = "agent:" + chat["id"]
        task = self.router.create_task(actor, task_id="task-unknown")
        cfg.append_jsonl(cfg.events_path(self.home, task["id"]), {"kind": "turn_end", "status": "replied", "ts": 100})
        cfg.append_jsonl(cfg.session_dir(self.home, task["id"]) / "log/journal.jsonl",
                         {"kind": "model_call", "cost_usd": None, "ts": 100})
        archive = Path(self.router.merge_task(actor, "task-unknown")["archive"])
        self.assertFalse((self.home / "states" / task["id"]).exists())
        stored = cfg.read_json(archive / "record.json", {})["model_usage"]
        self.assertEqual(stored["unknown_days"], [time.strftime("%Y-%m-%d", time.localtime(100.0))])
        tracker = ModelUsageTracker(self.home)
        self.assertEqual(tracker.refresh(100_000), (0.0, 0.0, False))
        self.assertEqual(tracker.refresh(100_000 + 86_400_000), (0.0, 0.0, True))

    def test_merge_hint_uses_shared_archive_grace_config(self):
        chat = self.router.create_chat("local", "main")
        actor = "agent:" + chat["id"]
        cfg.write_config(self.home, {**cfg.read_config(self.home), "task_archive_grace_hours": 2})
        self.assertEqual(self.router._task_archive_grace_s(), 7200)
        now = 100000.0
        for n in range(32):
            t = self.router.create_task(actor, task_id=f"old-{n}")
            cfg.append_jsonl(cfg.events_path(self.home, t["id"]),
                             {"kind": "turn_end", "status": "replied", "ts": now - 7300 - n})
        for n in range(5):
            t = self.router.create_task(actor, task_id=f"recent-{n}")
            cfg.append_jsonl(cfg.events_path(self.home, t["id"]),
                             {"kind": "turn_end", "status": "replied", "ts": now - 60})
        with patch.object(cfg, "now", return_value=now):
            self.assertFalse(self.router.merge_hint(chat["id"]))
            t = self.router.create_task(actor, task_id="old-32")
            cfg.append_jsonl(cfg.events_path(self.home, t["id"]),
                             {"kind": "turn_end", "status": "replied", "ts": now - 7201})
            hint = self.router.merge_hint(chat["id"])
        self.assertIn("old-31", hint)
        self.assertNotIn("recent-", hint)
        recent = self.router.create_task(actor, task_id="config-check")
        cfg.append_jsonl(
            cfg.events_path(self.home, recent["id"]),
            {"kind": "turn_end", "status": "replied", "ts": now - 3600},
        )
        result = self.router.merge_task(actor, recent["id"], now=now)
        self.assertEqual(result, {"id": recent["id"], "archive": None, "pending": True})

    def test_merge_marks_recent_task_and_runtime_archives_after_grace_period(self):
        from multi_freehand.runtime import viewertrace

        chat = self.router.create_chat("local", "main")
        actor = "agent:" + chat["id"]
        task = self.router.create_task(actor, transcript_items=[])
        completed = 100000.0
        cfg.append_jsonl(
            cfg.events_path(self.home, task["id"]),
            {"kind": "turn_end", "status": "replied", "ts": completed},
        )
        result = self.router.merge_task(actor, task["id"], now=completed + 600)
        self.assertEqual(result, {"id": task["id"], "archive": None, "pending": True})
        record = cfg.read_agent_record(self.home, task["id"])
        self.assertTrue(record["archive_pending"])
        self.assertEqual(record["archive_after"], completed + 86400)
        self.assertTrue(cfg.agent_dir(self.home, task["id"]).exists())
        lines = viewertrace.build_view(self.home)["snapshot"]["state"]["lines"]
        self.assertIn(task["id"], lines)
        self.assertEqual(lines[task["id"]]["state"], "archived")

        self.assertEqual(self.router.archive_pending_tasks(now=completed + 86399), [])
        self.assertTrue(cfg.agent_dir(self.home, task["id"]).exists())
        self.assertEqual(self.router.archive_pending_tasks(now=completed + 86400), [task["id"]])
        self.assertFalse(cfg.agent_dir(self.home, task["id"]).exists())
        self.assertNotIn(task["id"], viewertrace.build_view(self.home)["snapshot"]["state"]["lines"])

    def test_task_ids_are_not_reused_after_archive_or_delete(self):
        chat = self.router.create_chat("local", "main")
        actor = "agent:" + chat["id"]
        first = self.router.create_task(actor)
        self.assertEqual(first["id"], "task-1")
        cfg.append_jsonl(
            cfg.events_path(self.home, "task-1"),
            {"ts": 1000, "kind": "turn_end", "status": "replied"},
        )
        self.router.merge_task(actor, "task-1")
        second = self.router.create_task(actor)
        self.assertEqual(second["id"], "task-2")
        self.router.delete_agent("task-2")
        third = self.router.create_task(actor)
        self.assertEqual(third["id"], "task-3")

    def test_task_ids_skip_existing_archives_and_event_sources(self):
        chat = self.router.create_chat("local", "legacy")
        cfg.write_json(
            self.home / "states" / chat["id"] / "merged/task-7-archive/record.json",
            {"id": "task-7", "kind": "task"},
        )
        cfg.append_jsonl(
            cfg.events_path(self.home, chat["id"]),
            {
                "ts": 1000,
                "kind": "turn_start",
                "turn": 1,
                "inputs": [{"source": "agent:task-9", "message": {"text": "old"}}],
            },
        )
        task = self.router.create_task("agent:" + chat["id"])
        self.assertEqual(task["id"], "task-10")

    def test_plugin_owned_state(self):
        plugins.install_bundled(self.home)
        from multi_freehand.runtime import plugin_settings
        plugin_settings.write(self.home, "qq", {"accounts": {}})
        self.assertTrue((self.home / "states/plugins/qq/config.json").exists())

    def test_offline_credential_migration(self):
        from multi_freehand.runtime import channels, migration
        plugins.install_bundled(self.home)
        old = self.home / "state/channels/qq/main.json"
        cfg.write_json(old, {"appId": "sample"})
        old.chmod(0o600)
        self.assertEqual(channels.read_channel_credential(self.home, "qq", "main"), {})
        migration.migrate_layout(self.home)
        self.assertEqual(channels.read_channel_credential(self.home, "qq", "main"), {"appId": "sample"})
        dest = self.home / "states/plugins/qq/accounts/main.json"
        self.assertEqual(dest.stat().st_mode & 0o777, 0o600)
        self.assertFalse(old.exists())

    def test_enable_custom_plugin_initializes_existing_chat_and_task(self):
        from multi_freehand.runtime import plugin_registry, plugin_settings
        directory = self.home / "plugins/lab"
        cfg.write_json(directory / "plugin.json", {"kind": "internal", "enabled": False,
                       "cli": ["python3", "setup.py"], "pluginInit": ["python3", "setup.py"],
                       "agentInit": ["python3", "setup.py"], "agentStateInit": ["python3", "setup.py"],
                       "storage": "custom.py"})
        cfg.write_text(directory / "setup.py", """import json, sys
from pathlib import Path
p = json.load(sys.stdin)
if 'agentDir' in p:
    (Path(p['agentDir']) / 'lab').mkdir(exist_ok=True)
elif 'stateDir' in p:
    assert p['agent_id'] == p['agent']['id'] == Path(p['stateDir']).name
    (Path(p['stateDir']) / 'lab-state').mkdir(exist_ok=True)
else:
    (Path(p['pluginDir']) / 'private').mkdir(exist_ok=True)
""")
        cfg.write_text(directory / "custom.py", """import json
def exchange(root, operation, data):
    path = root / 'private' / 'settings'
    if operation == 'config.write':
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data['value']))
    elif operation == 'config.read':
        return json.loads(path.read_text())
""")
        chat = self.router.create_chat("local", "a")
        task = self.router.create_task("agent:" + chat["id"])
        self.assertFalse((directory / "private").exists())
        plugin_registry.set_plugin_enabled(self.home, "lab", True)
        self.assertTrue(all((cfg.agent_dir(self.home, r["id"]) / "lab").is_dir() for r in (chat, task)))
        self.assertTrue(all((cfg.state_dir(self.home, r["id"]) / "lab-state").is_dir() for r in (chat, task)))
        plugin_settings.write(self.home, "lab", {"value": 123})
        self.assertEqual(plugin_settings.read(self.home, plugin_registry.get_plugin(self.home, "lab")), {"value": 123})
        self.assertFalse((directory / "state").exists())
        self.assertFalse((directory / "CHAT_PREFIX.md").exists())
        self.assertFalse((directory / "TASK_PREFIX.md").exists())
