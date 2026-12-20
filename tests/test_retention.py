import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from multi_freehand.runtime import calltrace, config as cfg, retention, instance_api as viewer


class RetentionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        cfg.ensure_layout(self.home)
        self.now = 1_800_000_000.0

    def write_trace(self, agent_id, entries):
        trace_dir = cfg.state_dir(self.home, agent_id) / "trace"
        numbers = []
        for turn, ts, body, output in entries:
            with patch("multi_freehand.runtime.calltrace.time.time", return_value=ts):
                trace = calltrace.Trace(trace_dir)
                number = trace.request(body, "input", turn=turn)
                trace.response(number, True, output=output, usage={"input_tokens": 1})
            numbers.append(number)
        return trace_dir, numbers

    def test_retention_settings_and_viewer_update(self):
        self.assertEqual(
            retention.settings({}),
            {"traceDays": 14, "outputsDays": 7, "archiveDays": 14, "maxHomeGb": 10.0},
        )
        self.assertEqual(viewer.runtime_settings_payload(self.home)["retention"], retention.settings({}))
        updated = viewer.update_runtime_settings(
            self.home,
            {
                "retention": {
                    "traceDays": 30,
                    "outputsDays": 3,
                    "archiveDays": 60,
                    "maxHomeGb": 12.5,
                }
            },
        )
        self.assertEqual(
            updated["retention"],
            {"traceDays": 30, "outputsDays": 3, "archiveDays": 60, "maxHomeGb": 12.5},
        )
        self.assertEqual(
            cfg.read_config(self.home)["retention"],
            {"trace_days": 30, "outputs_days": 3, "archive_days": 60, "max_home_gb": 12.5},
        )
        for bad in (
            {"traceDays": 0},
            {"outputsDays": -1},
            {"archiveDays": 1.5},
            {"maxHomeGb": 0},
            {"unknown": 1},
        ):
            with self.assertRaises(ValueError):
                viewer.update_runtime_settings(self.home, {"retention": bad})

    def test_time_cleanup_compacts_trace_events_outputs_and_archives(self):
        old_item = {"role": "user", "content": "old context"}
        recent_item = {"role": "user", "content": "recent context"}
        trace_dir, numbers = self.write_trace(
            "chat-a",
            [
                (
                    1,
                    self.now - 20 * 86400,
                    {"model": "m", "input": [old_item]},
                    [{"type": "message", "content": "OLD_OUTPUT"}],
                ),
                (
                    2,
                    self.now - 3600,
                    {"model": "m", "input": [old_item, recent_item]},
                    [{"type": "message", "content": "RECENT_OUTPUT"}],
                ),
            ],
        )
        events = cfg.events_path(self.home, "chat-a")
        cfg.append_jsonl(events, {"ts": self.now - 20 * 86400, "kind": "turn_start", "turn": 1})
        cfg.append_jsonl(events, {"ts": self.now - 3600, "kind": "turn_end", "turn": 2, "status": "replied"})
        outputs = cfg.session_dir(self.home, "chat-a") / "log" / "outputs"
        old_output = outputs / "old.txt"
        new_output = outputs / "new.txt"
        cfg.write_text(old_output, "old")
        cfg.write_text(new_output, "new")
        old_time = self.now - 20 * 86400
        os.utime(old_output, (old_time, old_time))
        os.utime(new_output, (self.now - 3600, self.now - 3600))
        merged = cfg.state_dir(self.home, "chat-a") / "merged"
        old_archive = merged / "task-1-old"
        new_archive = merged / "task-2-new"
        cfg.write_text(old_archive / "record.json", "{}")
        cfg.write_text(new_archive / "record.json", "{}")
        os.utime(old_archive, (old_time, old_time))
        os.utime(new_archive, (self.now - 3600, self.now - 3600))
        config = {
            "retention": {
                "trace_days": 14,
                "outputs_days": 7,
                "archive_days": 14,
                "max_home_gb": 10,
            }
        }
        report = retention.cleanup(self.home, now=self.now, config=config)
        self.assertEqual(report["archives"], 1)
        self.assertFalse(old_archive.exists())
        self.assertTrue(new_archive.exists())
        self.assertFalse(old_output.exists())
        self.assertTrue(new_output.exists())
        rows = cfg.read_jsonl(events)
        self.assertEqual([row["turn"] for row in rows], [2])
        reader = calltrace.Reader(trace_dir)
        self.assertNotIn(numbers[0], reader.requests)
        self.assertIn(numbers[1], reader.requests)
        self.assertTrue(reader.check(numbers[1]))
        self.assertEqual(reader.body(numbers[1])["input"], [old_item, recent_item])
        blobs = (trace_dir / "blobs.jsonl").read_text(encoding="utf-8")
        self.assertNotIn("OLD_OUTPUT", blobs)
        self.assertIn("RECENT_OUTPUT", blobs)
        self.assertIn("old context", blobs)

    def test_guard_skips_busy_agents(self):
        outputs = cfg.session_dir(self.home, "chat-busy") / "log" / "outputs"
        path = outputs / "old.txt"
        cfg.write_text(path, "old")
        old_time = self.now - 20 * 86400
        os.utime(path, (old_time, old_time))
        config = {
            "retention": {
                "trace_days": 14,
                "outputs_days": 7,
                "archive_days": 14,
                "max_home_gb": 10,
            }
        }
        seen = []

        def busy(agent_id, action):
            seen.append(agent_id)
            return False

        retention.cleanup(self.home, now=self.now, config=config, guard=busy)
        self.assertEqual(seen, ["chat-busy"])
        self.assertTrue(path.exists())

        def idle(agent_id, action):
            action()
            return True

        retention.cleanup(self.home, now=self.now, config=config, guard=idle)
        self.assertFalse(path.exists())

    def test_size_cap_evicts_oldest_archives_outputs_and_trace(self):
        trace_dir, numbers = self.write_trace(
            "chat-cap",
            [
                (
                    1,
                    self.now - 10 * 86400,
                    {"model": "m", "input": [{"role": "user", "content": "a" * 400_000}]},
                    [{"type": "message", "content": "old"}],
                ),
                (
                    2,
                    self.now - 60,
                    {"model": "m", "input": [{"role": "user", "content": "recent"}]},
                    [{"type": "message", "content": "recent"}],
                ),
            ],
        )
        outputs = cfg.session_dir(self.home, "chat-cap") / "log" / "outputs"
        for index in range(2):
            path = outputs / f"out-{index}.txt"
            cfg.write_text(path, "x" * 150_000)
            os.utime(path, (self.now - 2 * 86400 + index, self.now - 2 * 86400 + index))
        merged = cfg.state_dir(self.home, "chat-cap") / "merged"
        for index in range(2):
            archive = merged / f"task-{index}"
            cfg.write_text(archive / "record.json", "x" * 250_000)
            os.utime(archive, (self.now - 3 * 86400 + index, self.now - 3 * 86400 + index))
        cap_bytes = 200_000
        config = {
            "retention": {
                "trace_days": 14,
                "outputs_days": 7,
                "archive_days": 14,
                "max_home_gb": cap_bytes / (1024 ** 3),
            }
        }
        report = retention.cleanup(self.home, now=self.now, config=config)
        self.assertLessEqual(retention.home_bytes(self.home), cap_bytes)
        self.assertFalse(merged.exists() and any(merged.iterdir()))
        self.assertFalse(outputs.exists() and any(outputs.iterdir()))
        reader = calltrace.Reader(trace_dir)
        self.assertNotIn(numbers[0], reader.requests)
        self.assertIn(numbers[1], reader.requests)
        self.assertTrue(reader.check(numbers[1]))
        self.assertEqual(report["archives"], 2)
        self.assertEqual(report["outputs"], 2)


if __name__ == "__main__":
    unittest.main()
