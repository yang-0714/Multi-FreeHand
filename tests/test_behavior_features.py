import json
import tempfile
import unittest
from pathlib import Path

from multi_freehand.runtime import calltrace, config as cfg, prompts
from multi_freehand.runtime.agent import Agent, ModelError, item_text


BEHAVIOR_SCRIPT = r"""
import json
import sys
from pathlib import Path

command = sys.argv[1]
data = json.load(sys.stdin)
with (Path.cwd() / "call-log.jsonl").open("a", encoding="utf-8") as log:
    log.write(json.dumps({"command": command, "input": data}, ensure_ascii=False) + "\n")

if command == "expect_behavior":
    descriptions = [entry.get("description", "") for entry in data if isinstance(entry, dict)]
    if "empty-out" in descriptions:
        output = []
    elif "two-out" in descriptions:
        output = [
            {"type": "output", "description": "answer briefly"},
            {"type": "bash", "description": "inspect price"},
        ]
    elif any(description.strip() == "inspect price" for description in descriptions):
        output = [{"type": "output", "description": "second expected"}]
    elif any(description.strip() for description in descriptions):
        output = [{"type": "output", "description": "first expected"}]
    else:
        output = []
    print(json.dumps(output, ensure_ascii=False))
else:
    raise SystemExit("unknown command: " + command)
"""


def text_response(text: str) -> dict:
    return {
        "output": [{
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": text}],
        }],
        "status": "completed",
        "usage": {"input_tokens": 10, "output_tokens": 2},
    }


def tool_response() -> dict:
    return {
        "output": [{
            "type": "function_call",
            "call_id": "c1",
            "name": "bash",
            "arguments": json.dumps({"command": "echo hi", "description": "inspect price"}),
        }],
        "status": "completed",
        "usage": {"input_tokens": 10, "output_tokens": 2},
    }


def trace_response(agent: Agent, response: dict) -> dict:
    """Simulate the trace records that a real provider call writes for this response."""
    agent._req = agent.trace.request(
        {"input": list(agent.items)},
        "input",
        agent.meta["turn"],
        step=agent._trace_step,
        hints=agent._step_hints,
        inputs=agent._step_inputs,
    )
    agent.trace.response(agent._req, True, output=response.get("output"), usage=response.get("usage"))
    return response


class BehaviorFeatureTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "home"
        self.session = Path(tmp.name) / "session"
        cfg.ensure_layout(self.home)
        self.script = self.home / "agents/shared/behavior/behavior_features.py"
        self.script.write_text(BEHAVIOR_SCRIPT, encoding="utf-8")
        self.log = self.home / "call-log.jsonl"

    def agent(self, *, enabled: bool = True) -> Agent:
        session = self.session
        session.mkdir(parents=True, exist_ok=True)
        agent = Agent(session)
        agent.log_to_stderr = False
        agent.cfg["status_line"] = False
        agent.cfg["behavior_features"] = {"enabled": enabled, "timeout_s": 2}
        agent.instance_home = self.home
        agent.workdir = self.home
        agent.save_transcript()
        return agent

    def calls(self, command: str | None = None) -> list[dict]:
        if not self.log.exists():
            return []
        rows = [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines() if line]
        return [row for row in rows if command is None or row.get("command") == command]

    def behavior_records(self, agent: Agent) -> list[dict]:
        reader = calltrace.Reader(agent.trace.dir)
        return [rec for rec in reader.notes if rec.get("kind") == "behavior"]

    def test_note_is_injected_for_user_step_and_removed_after_call(self):
        agent = self.agent()
        agent.append_step_input(agent.provider.user([{"type": "input_text", "text": "查价格"}]))
        agent.tool_bash = lambda args, k: "tool-out"
        seen: list[list[str]] = []

        def model():
            seen.append([item_text(item) for item in agent.items])
            if len(seen) == 1:
                return trace_response(agent, tool_response())
            return trace_response(agent, text_response("OK final reply"))

        agent.call_model = model
        status, _ = agent.run_turn()
        self.assertEqual(status, "done")

        header = "[harness] Expected behaviors and descriptions based on past experience, for reference only:"
        self.assertIn(f"{header}\noutput: first expected", seen[0])
        self.assertTrue(seen[0][-1].endswith("output: first expected"))
        self.assertNotIn("first expected", "\n".join(seen[1]))
        self.assertIn(f"{header}\noutput: second expected", seen[1])
        self.assertTrue(seen[1][-1].endswith("output: second expected"))
        transcript = agent.transcript_path.read_text(encoding="utf-8")
        self.assertIn("tool-out", transcript)
        self.assertNotIn("[harness]", transcript)

        calls = self.calls("expect_behavior")
        self.assertEqual(
            [row["input"] for row in calls],
            [
                [{"type": "input", "description": "查价格"}],
                [{"type": "bash", "description": "inspect price"}],
            ],
        )
        behavior = self.behavior_records(agent)
        self.assertEqual([rec["status"] for rec in behavior], ["injected", "injected"])
        reader = calltrace.Reader(agent.trace.dir)
        self.assertTrue(all(rec["n"] in reader.requests for rec in behavior))
        self.assertNotIn("match", behavior[0])
        self.assertFalse((self.home / "runtime/behavior/cases.jsonl").exists())
        self.assertIsNone(agent._behavior_note_item)
        self.assertIsNone(agent._behavior_status)
        self.assertEqual(agent._behavior_inputs, [])

    def test_trace_links_behavior_input_and_output(self):
        agent = self.agent()
        agent.append_step_input(agent.provider.user([{"type": "input_text", "text": "查价格"}]))
        agent.call_model = lambda: trace_response(agent, text_response("bad reply"))
        status, _ = agent.run_turn()
        self.assertEqual(status, "done")

        reader = calltrace.Reader(agent.trace.dir)
        behavior = [rec for rec in reader.notes if rec.get("kind") == "behavior"]
        self.assertEqual(len(behavior), 1)
        record = behavior[0]
        self.assertEqual(record["status"], "injected")
        n = record["n"]
        self.assertIn(n, reader.requests)
        body = reader.body(n)
        self.assertTrue(any(
            "[harness] Expected behaviors and descriptions based on past experience, for reference only:\noutput: first expected" in item_text(item)
            for item in body["input"]
        ))
        output = reader.output(n)
        self.assertIsNotNone(output)
        self.assertIn("bad reply", json.dumps(output, ensure_ascii=False))

    def test_behavior_input_ignores_turn_temporary_text(self):
        agent = self.agent()
        combined = agent.provider.user([{
            "type": "input_text",
            "text": "real question\n\n[attachment from channel:local:u - visible only during this turn]\n{}",
        }])
        persistent = agent.provider.user([{"type": "input_text", "text": "real question"}])
        agent.append_turn_message(combined, persistent)
        agent.append_turn_block(
            agent.provider.user([{
                "type": "input_text",
                "text": ("[expect from channel:local:u - reply to this source with the message tool before "
                         "ending this turn]\n{}"),
            }]),
            "expect",
        )
        agent.call_model = lambda: trace_response(agent, text_response("OK final reply"))
        status, _ = agent.run_turn()
        self.assertEqual(status, "done")

        calls = self.calls("expect_behavior")
        self.assertEqual([row["input"] for row in calls], [[{"type": "input", "description": "real question"}]])
        self.assertEqual([rec["status"] for rec in self.behavior_records(agent)], ["injected"])

    def test_behavior_input_uses_delivery_description(self):
        from types import SimpleNamespace

        from multi_freehand.runtime.worker import Worker

        agent = self.agent()
        worker = Worker(SimpleNamespace(home=self.home), {"id": "chat-test"})
        worker._append_delivery(agent, {
            "id": "d1",
            "source": "channel:local:u",
            "delivery": "queue",
            "description": "用户真实输入",
            "message": {"text": "real question", "extra": 1},
            "attachment": {"secret": "attachment-only"},
            "expect": {"answer": "expected"},
        })
        agent.call_model = lambda: trace_response(agent, text_response("OK final reply"))
        status, _ = agent.run_turn()
        self.assertEqual(status, "done")
        self.assertEqual(
            [row["input"] for row in self.calls("expect_behavior")],
            [[{"type": "input", "description": "用户真实输入"}]],
        )

    def test_empty_effective_input_skips_expect_behavior(self):
        agent = self.agent()
        agent.append_turn_prefix("[harness] turn prefix (rebuilt at the start of each turn)")
        agent.notes.append("[harness] Turn start: a quick search of your home directory is recommended.")
        agent.append_turn_block(
            agent.provider.user([{
                "type": "input_text",
                "text": "[attachment from channel:local:u - visible only during this turn]\n{}",
            }]),
            "attachment",
        )
        agent.append_turn_message(
            agent.provider.user([{
                "type": "input_text",
                "text": ("   \n\n[expect from channel:local:u - reply to this source with the message tool "
                         "before ending this turn]\n{}"),
            }]),
            agent.provider.user([{"type": "input_text", "text": "   "}]),
        )
        agent.call_model = lambda: trace_response(agent, text_response("plain reply"))
        status, _ = agent.run_turn()
        self.assertEqual(status, "done")
        self.assertFalse(self.log.exists())
        self.assertEqual([rec["status"] for rec in self.behavior_records(agent)], ["no_input"])

    def test_default_script_returns_empty_output_without_error(self):
        self.script.unlink()
        cfg.ensure_layout(self.home)
        agent = self.agent()
        agent.append_step_input(agent.provider.user([{"type": "input_text", "text": "查价格"}]))
        seen: list[str] = []

        def model():
            seen.extend(item_text(item) for item in agent.items)
            return trace_response(agent, text_response("OK final reply"))

        agent.call_model = model
        status, _ = agent.run_turn()
        self.assertEqual(status, "done")
        self.assertFalse(any("[harness]" in text for text in seen))
        self.assertEqual([rec["status"] for rec in self.behavior_records(agent)], ["no_output"])
        journal = agent.log_dir / "journal.jsonl"
        if journal.exists():
            records = [json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines()]
            self.assertFalse(any(rec.get("kind") == "behavior_error" for rec in records))

    def test_two_outputs_render_one_per_line(self):
        agent = self.agent()
        agent.append_step_input(agent.provider.user([{"type": "input_text", "text": "two-out"}]))
        seen: list[list[str]] = []

        def model():
            seen.append([item_text(item) for item in agent.items])
            return trace_response(agent, text_response("OK final reply"))

        agent.call_model = model
        status, _ = agent.run_turn()
        self.assertEqual(status, "done")
        self.assertIn(
            "[harness] Expected behaviors and descriptions based on past experience, for reference only:\noutput: answer briefly\nbash: inspect price",
            seen[0],
        )

    def test_output_type_input_is_rejected(self):
        self.script.write_text(
            "import json, sys\njson.load(sys.stdin)\n"
            "print(json.dumps([{'type': 'input', 'description': 'bad'}]))\n",
            encoding="utf-8",
        )
        agent = self.agent()
        agent.append_step_input(agent.provider.user([{"type": "input_text", "text": "查价格"}]))
        seen: list[str] = []

        def model():
            seen.extend(item_text(item) for item in agent.items)
            return trace_response(agent, text_response("plain reply"))

        agent.call_model = model
        status, _ = agent.run_turn()
        self.assertEqual(status, "done")
        self.assertEqual([rec["status"] for rec in self.behavior_records(agent)], ["expect_error"])
        self.assertFalse(any("Expected behaviors and descriptions based on past experience" in text for text in seen))
        journal = agent.log_dir / "journal.jsonl"
        records = [json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines()]
        self.assertTrue(any(
            rec.get("kind") == "behavior_error" and "input" in rec.get("error", "")
            for rec in records
        ))

    def test_empty_output_injects_no_note(self):
        agent = self.agent()
        agent.append_step_input(agent.provider.user([{"type": "input_text", "text": "empty-out"}]))
        seen: list[str] = []

        def model():
            seen.extend(item_text(item) for item in agent.items)
            return trace_response(agent, text_response("OK final reply"))

        agent.call_model = model
        status, _ = agent.run_turn()
        self.assertEqual(status, "done")

        self.assertEqual(
            [row["input"] for row in self.calls("expect_behavior")],
            [[{"type": "input", "description": "empty-out"}]],
        )
        self.assertFalse(any("Expected behaviors and descriptions based on past experience" in text for text in seen))
        behavior = self.behavior_records(agent)
        self.assertEqual([rec["status"] for rec in behavior], ["no_output"])
        self.assertNotIn("match", behavior[0])

    def test_disabled_behavior_does_not_invoke_script(self):
        agent = self.agent(enabled=False)
        agent.append_step_input(agent.provider.user([{"type": "input_text", "text": "查价格"}]))
        seen: list[str] = []

        def model():
            seen.extend(item_text(item) for item in agent.items)
            return trace_response(agent, text_response("OK final reply"))

        agent.call_model = model
        status, _ = agent.run_turn()
        self.assertEqual(status, "done")
        self.assertFalse(self.log.exists())
        self.assertEqual([rec["status"] for rec in self.behavior_records(agent)], ["disabled"])
        self.assertFalse(any("Expected behaviors and descriptions based on past experience" in text for text in seen))

    def test_missing_script_does_not_block_loop(self):
        self.script.unlink()
        agent = self.agent()
        agent.append_step_input(agent.provider.user([{"type": "input_text", "text": "查价格"}]))
        agent.tool_bash = lambda args, k: "tool-out"
        seen: list[list[str]] = []

        def model():
            seen.append([item_text(item) for item in agent.items])
            if len(seen) == 1:
                return trace_response(agent, tool_response())
            return trace_response(agent, text_response("OK final reply"))

        agent.call_model = model
        status, _ = agent.run_turn()
        self.assertEqual(status, "done")
        self.assertEqual(len(seen), 2)
        self.assertIn("tool-out", agent.transcript_path.read_text(encoding="utf-8"))
        self.assertEqual(
            [rec["status"] for rec in self.behavior_records(agent)],
            ["expect_error", "expect_error"],
        )
        journal = agent.log_dir / "journal.jsonl"
        records = [json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines()]
        self.assertTrue(any(
            rec.get("kind") == "behavior_error" and "script not found" in rec.get("error", "")
            for rec in records
        ))

    def test_hook_exception_does_not_block_loop(self):
        from unittest import mock

        agent = self.agent()
        agent.append_step_input(agent.provider.user([{"type": "input_text", "text": "查价格"}]))
        agent.call_model = lambda: trace_response(agent, text_response("plain reply"))
        with mock.patch("multi_freehand.runtime.agent._behavior.expect_behavior",
                        side_effect=RuntimeError("boom")):
            status, _ = agent.run_turn()
        self.assertEqual(status, "done")
        self.assertEqual([rec["status"] for rec in self.behavior_records(agent)], ["expect_error"])

    def test_script_error_does_not_block_model_call(self):
        self.script.write_text("print('not json')\n", encoding="utf-8")
        agent = self.agent()
        agent.append_step_input(agent.provider.user([{"type": "input_text", "text": "查价格"}]))
        seen: list[str] = []

        def model():
            seen.extend(item_text(item) for item in agent.items)
            return trace_response(agent, text_response("plain reply"))

        agent.call_model = model
        status, _ = agent.run_turn()
        self.assertEqual(status, "done")
        self.assertFalse(any("Expected behaviors and descriptions based on past experience" in text for text in seen))
        behavior = self.behavior_records(agent)
        self.assertEqual([rec["status"] for rec in behavior], ["expect_error"])
        self.assertNotIn("match", behavior[0])
        journal = agent.log_dir / "journal.jsonl"
        records = [json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines()]
        self.assertTrue(any(rec.get("kind") == "behavior_error" and rec.get("command") == "expect_behavior"
                            for rec in records))

    def test_invalid_utf8_script_output_does_not_block_model_call(self):
        self.script.write_bytes(b"import sys\nsys.stdout.buffer.write(b'\\xff\\xfe')\n")
        agent = self.agent()
        agent.append_step_input(agent.provider.user([{"type": "input_text", "text": "查价格"}]))
        agent.call_model = lambda: trace_response(agent, text_response("plain reply"))
        status, _ = agent.run_turn()
        self.assertEqual(status, "done")
        behavior = self.behavior_records(agent)
        self.assertEqual([rec["status"] for rec in behavior], ["expect_error"])
        journal = agent.log_dir / "journal.jsonl"
        records = [json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines()]
        self.assertTrue(any(rec.get("kind") == "behavior_error" and rec.get("command") == "expect_behavior"
                            for rec in records))

    def test_failed_model_call_records_injected(self):
        agent = self.agent()
        agent.append_step_input(agent.provider.user([{"type": "input_text", "text": "查价格"}]))

        def model():
            agent._req = agent.trace.request(
                {"input": list(agent.items)}, "input", agent.meta["turn"],
                step=agent._trace_step, hints=agent._step_hints, inputs=agent._step_inputs,
            )
            raise ModelError(400, "bad request")

        agent.call_model = model
        status, _ = agent.run_turn()
        self.assertEqual(status, "error")
        behavior = self.behavior_records(agent)
        self.assertEqual([rec["status"] for rec in behavior], ["injected"])
        self.assertNotIn("match", behavior[0])

    def test_system_prompt_describes_behavior_step_hook(self):
        for enabled in (True, False):
            cfg.write_config(self.home, {"behavior_features": {"enabled": enabled}})
            prompt = prompts.system_prompt(self.home)
            self.assertNotIn("Behavior features", prompt)
            self.assertIn("agents/shared/behavior/behavior_features.py", prompt)
            self.assertIn("expect_behavior", prompt)
            self.assertIn(
                "passing new behavior for this step",
                prompt,
            )
            self.assertIn(
                "Behavior is a `type` and `description` pair: `type` is `input` for a newly delivered message "
                "or a tool name for a previous step's tool call, with `description` summarizing it.",
                prompt,
            )
            self.assertIn(
                "The script returns expected behaviors in the same form; their `type` is `output` for a plain "
                "text reply or a tool name.",
                prompt,
            )
            self.assertIn("At the end of the step, the expected behavior is removed.", prompt)
            self.assertNotIn("Your tools and their fields and usage are described in the tool definitions.", prompt)
            self.assertNotIn("Memory is the spiritual preservation", prompt)
            self.assertNotIn("empty reply is recommended", prompt)


if __name__ == "__main__":
    unittest.main()
