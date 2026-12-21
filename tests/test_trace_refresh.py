import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from multi_freehand.runtime import calltrace, config as cfg, instance_api, trace_delta, viewertrace


class TraceRefreshTests(unittest.TestCase):
    def test_sync_reports_actual_prefetch_for_full_and_incremental_windows(self):
        minute = 60000
        view = {"generatedAt": 31 * minute, "snapshot": {"state": {"messages": {
            str(t): {"createdAt": t * minute} for t in (9, 10, 31, 32)}}},
                "steps": {"lines": {}, "errors": {}}}
        with patch.object(instance_api, "read_view", return_value=view):
            for path in ("/api/snapshot", "/api/steps"):
                def fetch(query):
                    return instance_api.request(Path("test"), "GET", path + "?sync=1&" + query)
                query = f"start={20 * minute}&end={25 * minute}"
                full = fetch(query)
                self.assertEqual(full["window"], {"start": 10 * minute, "end": 31 * minute})
                if path.endswith("snapshot"):
                    self.assertEqual(set(full["snapshot"]["state"]["messages"]), {"10", "31"})
                view["generatedAt"] = 32 * minute
                diff = fetch(query + "&since=" + full["version"])
                self.assertEqual(diff["base"], full["version"])
                self.assertEqual(diff["window"]["end"], 32 * minute)
                if path.endswith("snapshot"):
                    self.assertEqual(set(diff["delta"]["messages"]["put"]), {"32"})
                live = fetch("minutes=5&since=" + diff["version"])
                self.assertEqual(live["base"], diff["version"])
                self.assertEqual(live["window"], {"start": 17 * minute, "end": 32 * minute})
                self.assertIsNone(fetch(f"start={50 * minute}&end={55 * minute}")["window"])
                view["generatedAt"] = 31 * minute

    def test_window_delta_sends_only_changed_rows_and_resets_unknown_versions(self):
        def sync(rows, since="", home="a"):
            return trace_delta.response(home, "/api/snapshot", {
                "snapshot": {"state": {"turns": rows}}, "generatedAt": 1}, since)
        old = sync({"expired": 1, "unchanged": 2, "running": 3})
        rows = {"unchanged": 2, "running": 4, "new": 5}
        delta = sync(rows, old["version"])
        self.assertEqual(delta["delta"], {"turns": {"drop": ["expired"], "put": {"running": 4, "new": 5}}})
        self.assertNotIn("snapshot", delta)
        self.assertEqual(sync(rows, delta["version"])["delta"], {})
        self.assertIn("snapshot", sync(rows, old["version"], home="b"))
        self.assertIn("snapshot", sync(rows, "expired-version"))

    def test_tool_results_follow_retained_and_replaced_request_prefixes(self):
        with tempfile.TemporaryDirectory() as tmp:
            trace = calltrace.Trace(Path(tmp))
            first = {"type": "function_call_output", "call_id": "c", "output": "one"}
            second = {**first, "output": "two"}
            for items in ([first], [first, second], [second], [], [first]):
                trace.request({"input": items}, "input", 1)
            trace.request({"messages": [{"role": "tool", "tool_call_id": "c", "content": "three"}]}, "messages", 1)
            outputs = viewertrace._collect_tool_outputs(calltrace.Reader(Path(tmp)))
            self.assertEqual(outputs["c"], [(1, "one"), (2, "one"), (2, "two"), (3, "two"),
                                            (5, "one"), (6, "three")])

    def test_refresh_reuses_idle_history_and_invalidates_only_changed_lines(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            traces = {}
            for agent in ("alpha", "beta"):
                cfg.write_agent_record(home, {"id": agent, "kind": "task", "created_at": 10})
                traces[agent] = calltrace.Trace(cfg.state_dir(home, agent) / "trace")
                traces[agent].request({"input": []}, "input", 1)

            def refresh():
                instance_api._VIEW_CACHE["at"] = 0
                view = instance_api.read_view(home)
                return view["snapshot"], view["steps"]

            with patch.object(calltrace, "Reader", wraps=calltrace.Reader) as reader:
                original = refresh()
                reader.reset_mock()
                self.assertEqual(original, refresh())
                reader.assert_not_called()

                traces["beta"].response(1, True, output=[])
                result = refresh()
                self.assertEqual(result[1]["lines"]["beta"][0]["status"], "completed")
                reader.assert_called_once_with(cfg.state_dir(home, "beta") / "trace")

            fresh = viewertrace.build_view(home)
            self.assertEqual(result, (fresh["snapshot"], fresh["steps"]))
