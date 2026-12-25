import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from multi_freehand.runtime.agent import Agent, Cancelled, ModelError, item_text


def reply(text="done", *, incomplete=False):
    if text == "done" and not incomplete:
        return {"status": "completed", "output": [{"type": "function_call", "name": "finish", "call_id": "end",
                "arguments": json.dumps({"description": text, "steps": []})}]}
    return {
        "output": [{"type": "message", "role": "assistant",
                    "content": [{"type": "output_text", "text": text}]}],
        "status": "incomplete" if incomplete else "completed",
        "usage": {"input_tokens": 10, "output_tokens": 2},
    }


class HarnessNoteTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.agent = Agent(Path(tmp.name))
        self.agent.log_to_stderr = False
        self.agent.cfg["status_line"] = False
        self.agent.save_transcript()

    def test_step_end_and_before_step_notes_arrive_together(self):
        agent = self.agent
        starts, requests = [], []

        def before_step(current):
            starts.append(json.loads(current.transcript_path.read_text())["items"])
            current.notes.append(f"[harness] before step {len(starts)}")

        def model():
            requests.append([item_text(item) for item in agent.items])
            return reply("partial", incomplete=True) if len(requests) == 1 else reply()

        agent.before_step = before_step
        with patch.object(agent, "call_model", side_effect=model):
            self.assertEqual(agent.run_turn()[0], "done")
        self.assertFalse(any("response was cut off" in item_text(item) for item in starts[1]))
        combined = [text for text in requests[1] if "response was cut off" in text]
        self.assertEqual(len(combined), 1)
        self.assertIn("before step 2", combined[0])
        self.assertNotIn("[harness]", agent.transcript_path.read_text())

    def test_submit_waits_for_before_step_to_flush(self):
        agent = self.agent
        agent.notes.append("[harness] waiting")

        def before_step(current):
            self.assertFalse(any("waiting" in item_text(item) for item in current.items))
            current.notes.append("[harness] ready")

        def model():
            notes = [item_text(item) for item in agent.items if "waiting" in item_text(item)]
            self.assertEqual(notes, ["[harness] waiting\n[harness] ready"])
            return reply()

        agent.before_step = before_step
        with patch.object(agent, "sync"), patch.object(agent, "call_model", side_effect=model):
            self.assertEqual(agent.submit("question")[0], "replied")

    def test_normal_and_empty_reply_gates_wait_for_next_step(self):
        for empty in (False, True):
            with self.subTest(empty=empty):
                agent = self.agent
                starts, requests = [], []

                def before_step(current):
                    starts.append([item_text(item) for item in current.items])
                    current.notes.append(f"[harness] before step {len(starts)}")

                def model():
                    requests.append([item_text(item) for item in agent.items])
                    if len(requests) == 1:
                        return {"status": "completed", "output": [{
                            "type": "function_call", "name": "message", "call_id": "c1",
                            "arguments": "{}",
                        }]}
                    return reply("" if empty and len(requests) == 2 else "done")

                agent.before_step = before_step
                agent.before_turn_end = lambda *_: "[harness] keep going" if len(requests) == 2 else None
                with patch.object(agent, "call_model", side_effect=model):
                    self.assertEqual(agent.run_turn()[0], "done")
                self.assertFalse(any("keep going" in text for text in starts[2]))
                gate = next(text for text in requests[2] if "keep going" in text)
                self.assertIn("before step 3", gate)
                self.assertEqual(agent.notes, [])

    def test_stopped_turn_discards_unflushed_notes(self):
        agent = self.agent
        agent.cfg["max_turns"] = 1
        with patch.object(agent, "call_model", return_value=reply("partial", incomplete=True)):
            self.assertEqual(agent.run_turn()[0], "stopped_max_turns")
        self.assertEqual(agent.notes, [])
        self.assertNotIn("[harness]", agent.transcript_path.read_text())

    def test_overflow_across_exception_and_response_compacts_only_once(self):
        agent = self.agent
        agent.cfg["context_window"] = 100000
        oversized = reply()
        oversized["usage"] = {"input_tokens": 100001}
        with patch.object(agent, "call_model", side_effect=[ModelError(413, "too large"), oversized]) as model, \
             patch.object(agent, "compact_context", side_effect=lambda *, force=False: force) as compact:
            self.assertEqual(agent.run_turn()[0], "context_full")
        self.assertEqual(model.call_count, 2)
        self.assertEqual(sum(c.kwargs.get("force", False) for c in compact.call_args_list), 1)

    def test_image_rejection_without_images_does_not_retry(self):
        with patch.object(self.agent, "call_model", side_effect=ModelError(400, "image rejected")) as model:
            self.assertEqual(self.agent.run_turn()[0], "error")
        model.assert_called_once()

    def test_rejected_transcript_note_waits_for_retry_step(self):
        agent = self.agent
        starts, requests = [], []
        agent.edited_pending = True

        def before_step(current):
            starts.append([item_text(item) for item in current.items])
            current.notes.append(f"[harness] before step {len(starts)}")

        def model():
            requests.append([item_text(item) for item in agent.items])
            if len(requests) == 1:
                raise ModelError(400, "invalid input")
            self.assertEqual(len(agent._step_hints), 2)
            return reply()

        agent.before_step = before_step
        with patch.object(agent, "call_model", side_effect=model):
            self.assertEqual(agent.run_turn()[0], "done")
        self.assertFalse(any("API rejected" in text for text in starts[1]))
        hint = next(text for text in requests[1] if "API rejected" in text)
        self.assertIn("before step 2", hint)
        self.assertNotIn("[harness]", agent.transcript_path.read_text())

    def test_cancelled_turn_cleans_notes_but_next_turn_gets_interrupt_hint(self):
        agent = self.agent

        def before_step(current):
            current.notes.append("[harness] abandoned")
            raise Cancelled()

        agent.before_step = before_step
        with patch.object(agent, "sync"), self.assertRaises(Cancelled):
            agent.submit("question")
        self.assertEqual(agent.notes, ["[harness] the user interrupted your previous turn."])
        agent.before_step = None

        def model():
            text = "\n".join(map(item_text, agent.items))
            self.assertIn("interrupted your previous turn", text)
            self.assertNotIn("abandoned", text)
            return reply()

        with patch.object(agent, "sync"), patch.object(agent, "call_model", side_effect=model):
            self.assertEqual(agent.submit("continue")[0], "replied")
