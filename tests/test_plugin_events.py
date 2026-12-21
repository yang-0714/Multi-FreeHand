import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class PluginEventsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)

    def call(self, plugin, op, args=None, *, actor="alice", agent=None, error=False):
        command = [sys.executable, str(ROOT / "plugins/internal" / plugin / "cli.py"), op]
        data = None
        if op == "events":
            data = json.dumps({"agent": agent or {"id": actor, "kind": "chat"}})
        else:
            command.append(json.dumps(args or {}))
        proc = subprocess.run(command, input=data, text=True, capture_output=True, timeout=10,
                              env={**os.environ, "MULTI_FREEHAND_HOME": str(self.home),
                                   "MULTI_FREEHAND_AGENT": "agent:" + actor})
        if error:
            self.assertNotEqual(proc.returncode, 0)
            return
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def test_memory_events_record_actor_time_and_reference_without_body(self):
        private = self.call("memory", "add", {"kind": "event", "text": "private body"})
        public = self.call("memory", "add", {"kind": "event", "scope": "global", "text": "public body"})
        state = self.home / "plugins/internal/memory/state/state.json"
        before = state.read_bytes()
        batch = self.call("memory", "events")
        self.assertEqual(state.read_bytes(), before)
        self.assertEqual([e["resourceId"] for e in batch["events"]],
                         [private["memoryId"], public["memoryId"]])
        for event in batch["events"]:
            self.assertEqual(event["actor"], "agent:alice")
            self.assertEqual(event["type"], "memory.add")
            self.assertGreater(event["at"], 0)
            self.assertTrue(event["id"])
        self.assertNotIn("body", json.dumps(batch))
        other = self.call("memory", "events", actor="bob")
        self.assertEqual([e["resourceId"] for e in other["events"]], [public["memoryId"]])
        self.assertEqual(self.call("memory", "events"), batch)
        self.call("memory", "forget", {"memoryId": private["memoryId"]})
        delta = self.call("memory", "events")["events"][len(batch["events"]):]
        self.assertEqual([e["type"] for e in delta], ["memory.forget"])
        self.assertEqual(self.call("memory", "events", actor="bob"), other)

    def test_reads_failed_writes_and_idempotent_resolve_do_not_create_events(self):
        row = self.call("memory", "add", {"kind": "promise", "text": "secret"})
        self.call("memory", "resolve", {"memoryId": row["memoryId"]})
        before = self.call("memory", "events")
        self.call("memory", "get", {"memoryId": row["memoryId"]})
        self.call("memory", "find")
        self.call("memory", "resolve", {"memoryId": row["memoryId"]})
        self.call("memory", "resolve", {"memoryId": row["memoryId"], "outcome": "cancelled"}, error=True)
        self.assertEqual(self.call("memory", "events"), before)

    def test_retention_bounds_storage_and_preserves_same_timestamp_order(self):
        script = """
import sys
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv[1]) / 'plugins'))
from _shared import common as c
from _shared import events
state = {}
c.now_ms = lambda: 1234
for i in range(10005):
    events.append(state, actor='agent:alice', kind='memory.add', resource=str(i), audience={'lineId': None})
c.write_json(Path(sys.argv[2]) / 'plugins/internal/memory/state/state.json', state)
"""
        proc = subprocess.run([sys.executable, "-c", script, str(ROOT), str(self.home)],
                              capture_output=True, text=True,
                              env={**os.environ, "MULTI_FREEHAND_HOME": str(self.home)})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        first = self.call("memory", "events")
        rows = first["events"]
        self.assertEqual(len(rows), 10000)
        self.assertEqual(len({e["id"] for e in rows}), 10000)
        self.assertEqual({e["at"] for e in rows}, {1234})
        self.assertEqual([rows[0]["seq"], rows[-1]["seq"]], [6, 10005])
        (self.home / "config.json").write_text(json.dumps({"pluginEvents": {"retain": 4}}))
        self.assertEqual(len(self.call("memory", "events")["events"]), 4)
        state = self.home / "plugins/internal/memory/state/state.json"
        self.assertEqual(len(json.loads(state.read_text())["events"]), 4)
        self.call("memory", "add", {"kind": "event", "text": "new"})
        self.assertEqual(len(json.loads(state.read_text())["events"]), 4)

    def test_social_events_follow_the_changed_loop_channel_without_body(self):
        qq = {"channel": "qq", "account": "home", "externalUserId": "q"}
        lark = {"channel": "lark", "account": "work", "externalUserId": "l"}
        person = self.call("social", "upsert", qq)
        self.call("social", "link", {"personId": person["personId"], **lark})
        def read(route):
            return self.call("social", "events",
                             agent={"id": "reader", "kind": "chat", **route})["events"]
        q0, l0 = read(qq), read(lark)
        updated = self.call("social", "record", {"personId": person["personId"],
                           "openLoop": "private followup", "loopIdentity": qq, "loopRef": "request-1"})
        batch = read(qq)[len(q0):]
        self.assertEqual([e["type"] for e in batch], ["social.loop_opened"])
        self.assertEqual(batch[0]["resourceId"], person["personId"])
        self.assertNotIn("private followup", json.dumps(batch))
        self.assertEqual(read(lark), l0)
        self.call("social", "record", {"personId": person["personId"],
                  "closeLoopId": updated["loops"][0]["loopId"]})
        self.assertEqual(read(qq)[-1]["type"], "social.loop_closed")


if __name__ == "__main__":
    unittest.main()
