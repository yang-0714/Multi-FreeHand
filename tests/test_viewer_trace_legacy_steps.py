"""Legacy trace steps without a `step` field must not swallow newer steps."""
from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path

from multi_freehand.runtime import calltrace, viewertrace
from multi_freehand.runtime import config as cfg
from scripts.migrate_trace_steps import migrate


class LegacyStepKeyTests(unittest.TestCase):
    def test_legacy_request_number_does_not_collide_with_new_turn_step(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            agent_id = "chat-local-legacy"
            cfg.write_agent_record(home, {
                "id": agent_id,
                "kind": "chat",
                "channel": "local",
                "account": "legacy",
                "title": "local:legacy",
                "created_at": int(time.time() * 1000),
            })
            session_root = cfg.session_dir(home, agent_id)
            session_root.mkdir(parents=True, exist_ok=True)
            trace = calltrace.Trace(calltrace.trace_dir(session_root))
            body = {
                "model": "test-model",
                "input": [
                    {"type": "message", "role": "developer",
                     "content": [{"type": "input_text", "text": "system"}]},
                    {"type": "message", "role": "user",
                     "content": [{"type": "input_text", "text": "old"}]},
                ],
            }
            old_n = trace.request(body, "input", 1)
            trace.response(old_n, True, ts=time.time(), output=[
                {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "old reply"}]}
            ])
            # Simulate a trace written by the older runtime: request has no `step` field.
            requests_path = calltrace.trace_dir(session_root) / "requests.jsonl"
            records = [json.loads(line) for line in requests_path.read_text(encoding="utf-8").splitlines()]
            for record in records:
                if record.get("kind") == "request" and record.get("n") == old_n:
                    record.pop("step", None)
            requests_path.write_text(
                "".join(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n" for record in records),
                encoding="utf-8",
            )

            new_body = {
                "model": "test-model",
                "input": [
                    {"type": "message", "role": "developer",
                     "content": [{"type": "input_text", "text": "system"}]},
                    {"type": "message", "role": "user",
                     "content": [{"type": "input_text", "text": "new"}]},
                ],
            }
            # New runtime records session-wide step numbers; this one matches the legacy request number.
            new_n = trace.request(new_body, "input", 2, step=old_n)
            trace.response(new_n, True, ts=time.time() + 1, output=[
                {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "new reply"}]}
            ])

            original = requests_path.read_bytes()
            backup = home / "backup"
            self.assertEqual(migrate(home, backup)["missing"], 1)
            self.assertEqual((backup / requests_path.relative_to(home)).read_bytes(), original)
            self.assertEqual(migrate(home)["missing"], 0)
            view = viewertrace.build_view(home)
            steps = view["steps"]["lines"][agent_id]
            self.assertEqual([step["id"].rsplit(":", 1)[-1] for step in steps], [
                f"call-{old_n}",
                f"call-{new_n}",
            ])
            self.assertEqual([step["text"] for step in steps], ["old reply", "new reply"])
            self.assertEqual(steps[1]["step"], new_n)


if __name__ == "__main__":
    unittest.main()
