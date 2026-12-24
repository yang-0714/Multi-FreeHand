import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from multi_freehand import cli
from multi_freehand.runtime import behavior, calltrace, config as cfg, control, instance_api, prompts
from multi_freehand.runtime.agent import Agent, ModelError, item_text


BEHAVIOR_MODULE = r"""
import json
from pathlib import Path

from multi_freehand.runtime import behavior


LOG = Path(__file__).resolve().parents[3] / "call-log.jsonl"


@behavior.bind
def expect_behavior(context):
    with LOG.open("a", encoding="utf-8") as log:
        log.write(json.dumps({
            "inputs": context["inputs"],
            "descriptions": context["descriptions"],
            "context": context,
        }, ensure_ascii=False) + "\n")
    descriptions = [entry for entry in context["inputs"] + context["descriptions"] if isinstance(entry, str)]
    if "empty-out" in descriptions:
        return []
    if "two-out" in descriptions:
        return ["answer briefly", "inspect price"]
    if any(description.strip() == "inspect price" for description in descriptions):
        return ["second expected"]
    if any(description.strip() for description in descriptions):
        return ["first expected"]
    return []
"""


TWO_BIND_MODULE = r"""
from multi_freehand.runtime import behavior


@behavior.bind
def first(context):
    return []


@behavior.bind
def second(context):
    return []
"""


INVALID_OUTPUT_MODULE = r"""
from multi_freehand.runtime import behavior


@behavior.bind
def expect_behavior(context):
    return [{"type": "input", "description": "bad"}]
"""


RAISING_MODULE = r"""
from multi_freehand.runtime import behavior


@behavior.bind
def expect_behavior(context):
    raise ValueError("boom")
"""


def behavior_module(description: str) -> str:
    return f"""
from multi_freehand.runtime import behavior


@behavior.bind
def expect_behavior(context):
    return [{description!r}]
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
        self.module = self.home / "agents/shared/behavior/behavior_features.py"
        self.module.write_text(BEHAVIOR_MODULE, encoding="utf-8")
        self.log = self.home / "call-log.jsonl"

    def agent(self, *, enabled: bool = True) -> Agent:
        session = self.session
        session.mkdir(parents=True, exist_ok=True)
        agent = Agent(session)
        agent.log_to_stderr = False
        agent.cfg["status_line"] = False
        agent.cfg["behavior_features"] = {"enabled": enabled}
        agent.instance_home = self.home
        agent.workdir = self.home
        agent.save_transcript()
        return agent

    def calls(self) -> list[list[str]]:
        if not self.log.exists():
            return []
        rows = [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines() if line]
        return [row.get("inputs") for row in rows]

    def contexts(self) -> list[dict]:
        if not self.log.exists():
            return []
        rows = [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines() if line]
        return [row.get("context") for row in rows]

    def behavior_records(self, agent: Agent) -> list[dict]:
        reader = calltrace.Reader(agent.trace.dir)
        return [rec for rec in reader.notes if rec.get("kind") == "behavior"]

    def journal_records(self, agent: Agent) -> list[dict]:
        journal = agent.log_dir / "journal.jsonl"
        if not journal.exists():
            return []
        return [json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines() if line]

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
        self.assertIn(f"{header}\nfirst expected", seen[0])
        self.assertTrue(seen[0][-1].endswith("first expected"))
        self.assertNotIn("first expected", "\n".join(seen[1]))
        self.assertIn(f"{header}\nsecond expected", seen[1])
        self.assertTrue(seen[1][-1].endswith("second expected"))
        transcript = agent.transcript_path.read_text(encoding="utf-8")
        self.assertIn("tool-out", transcript)
        self.assertNotIn("[harness]", transcript)

        self.assertEqual(self.calls(), [["查价格"], ["查价格"]])
        self.assertEqual(
            [context["descriptions"] for context in self.contexts()],
            [[], ["inspect price"]],
        )
        records = self.behavior_records(agent)
        self.assertEqual([rec["status"] for rec in records], ["injected", "injected"])
        reader = calltrace.Reader(agent.trace.dir)
        self.assertTrue(all(rec["n"] in reader.requests for rec in records))
        self.assertNotIn("match", records[0])
        self.assertFalse((self.home / "runtime/behavior/cases.jsonl").exists())
        self.assertIsNone(agent._behavior_note_item)
        self.assertIsNone(agent._behavior_status)
        self.assertEqual(agent._behavior_inputs, [])
        self.assertEqual(agent._behavior_descriptions, [])
        self.assertEqual(agent._behavior_turn_inputs, [])
        self.assertEqual(agent._behavior_turn_descriptions, [])
        self.assertEqual(agent._behavior_tool_results, [])

    def test_context_has_turn_inputs_descriptions_and_latest_tool_results(self):
        agent = self.agent()
        agent.append_step_input(agent.provider.user([{"type": "input_text", "text": "查价格"}]))
        agent.tool_bash = lambda args, k: "tool-out"
        calls: list[int] = []

        def model():
            calls.append(len(calls) + 1)
            if len(calls) == 1:
                return trace_response(agent, tool_response())
            return trace_response(agent, text_response("OK final reply"))

        agent.call_model = model
        status, _ = agent.run_turn()
        self.assertEqual(status, "done")

        contexts = self.contexts()
        self.assertEqual(len(contexts), 2)
        self.assertEqual(contexts[0], {
            "inputs": ["查价格"],
            "descriptions": [],
            "tool_results": [],
        })
        self.assertEqual(contexts[1], {
            "inputs": ["查价格"],
            "descriptions": ["inspect price"],
            "tool_results": ["bash: tool-out"],
        })

        agent.append_step_input(agent.provider.user([{"type": "input_text", "text": "继续"}]))
        agent.call_model = lambda: trace_response(agent, text_response("second turn"))
        status, _ = agent.run_turn()
        self.assertEqual(status, "done")
        self.assertEqual(self.contexts()[-1], {
            "inputs": ["继续"],
            "descriptions": [],
            "tool_results": [],
        })

    def test_context_is_bounded(self):
        agent = self.agent()
        agent._behavior_turn_inputs = [f"input-{i}-" + "x" * 500 for i in range(25)]
        agent._behavior_turn_descriptions = [f"desc-{i}-" + "y" * 500 for i in range(25)]
        agent._behavior_tool_results = [f"result-{i}-" + "z" * 500 for i in range(12)]

        context = agent._behavior_context()

        self.assertEqual(len(context["inputs"]), 20)
        self.assertTrue(context["inputs"][0].startswith("input-5-"))
        self.assertEqual(len(context["inputs"][0]), 400)
        self.assertTrue(context["inputs"][-1].endswith("..."))
        self.assertEqual(len(context["descriptions"]), 20)
        self.assertTrue(context["descriptions"][0].startswith("desc-5-"))
        self.assertEqual(len(context["descriptions"][0]), 400)
        self.assertEqual(len(context["tool_results"]), 8)
        self.assertTrue(context["tool_results"][0].startswith("result-4-"))
        self.assertEqual(len(context["tool_results"][0]), 400)
        self.assertTrue(context["tool_results"][-1].endswith("..."))

    def test_trace_links_behavior_input_and_output(self):
        agent = self.agent()
        agent.append_step_input(agent.provider.user([{"type": "input_text", "text": "查价格"}]))
        agent.call_model = lambda: trace_response(agent, text_response("bad reply"))
        status, _ = agent.run_turn()
        self.assertEqual(status, "done")

        reader = calltrace.Reader(agent.trace.dir)
        records = [rec for rec in reader.notes if rec.get("kind") == "behavior"]
        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertEqual(record["status"], "injected")
        n = record["n"]
        self.assertIn(n, reader.requests)
        body = reader.body(n)
        self.assertTrue(any(
            "[harness] Expected behaviors and descriptions based on past experience, for reference only:\nfirst expected" in item_text(item)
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

        self.assertEqual(self.calls(), [["real question"]])
        self.assertEqual([rec["status"] for rec in self.behavior_records(agent)], ["injected"])

    def test_behavior_input_uses_delivery_description(self):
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
        self.assertEqual(self.calls(), [["用户真实输入"]])
        context = self.contexts()[0]
        self.assertEqual(context["inputs"], ["用户真实输入"])
        self.assertEqual(context["descriptions"], [])
        self.assertEqual(context["tool_results"], [])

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
        self.assertEqual(self.calls(), [])
        self.assertEqual([rec["status"] for rec in self.behavior_records(agent)], ["no_input"])

    def test_default_module_returns_empty_output_without_error(self):
        self.module.unlink()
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
        self.assertFalse(any(rec.get("kind") == "behavior_error" for rec in self.journal_records(agent)))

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
            "[harness] Expected behaviors and descriptions based on past experience, for reference only:\nanswer briefly\ninspect price",
            seen[0],
        )

    def test_non_string_output_is_rejected(self):
        self.module.write_text(INVALID_OUTPUT_MODULE, encoding="utf-8")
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
        self.assertTrue(any(
            rec.get("kind") == "behavior_error" and "strings" in rec.get("error", "")
            for rec in self.journal_records(agent)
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

        self.assertEqual(self.calls(), [["empty-out"]])
        self.assertFalse(any("Expected behaviors and descriptions based on past experience" in text for text in seen))
        records = self.behavior_records(agent)
        self.assertEqual([rec["status"] for rec in records], ["no_output"])
        self.assertNotIn("match", records[0])

    def test_disabled_behavior_does_not_call_behavior(self):
        agent = self.agent(enabled=False)
        agent.append_step_input(agent.provider.user([{"type": "input_text", "text": "查价格"}]))
        seen: list[str] = []

        def model():
            seen.extend(item_text(item) for item in agent.items)
            return trace_response(agent, text_response("OK final reply"))

        agent.call_model = model
        status, _ = agent.run_turn()
        self.assertEqual(status, "done")
        self.assertEqual(self.calls(), [])
        self.assertEqual([rec["status"] for rec in self.behavior_records(agent)], ["disabled"])
        self.assertFalse(any("Expected behaviors and descriptions based on past experience" in text for text in seen))

    def test_missing_module_does_not_block_loop(self):
        self.module.unlink()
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
        self.assertTrue(any(
            rec.get("kind") == "behavior_error" and "no behavior module found" in rec.get("error", "")
            for rec in self.journal_records(agent)
        ))

    def test_hook_exception_does_not_block_loop(self):
        agent = self.agent()
        agent.append_step_input(agent.provider.user([{"type": "input_text", "text": "查价格"}]))
        agent.call_model = lambda: trace_response(agent, text_response("plain reply"))
        with mock.patch("multi_freehand.runtime.agent._behavior.expect_behavior",
                        side_effect=RuntimeError("boom")):
            status, _ = agent.run_turn()
        self.assertEqual(status, "done")
        self.assertEqual([rec["status"] for rec in self.behavior_records(agent)], ["expect_error"])

    def test_module_syntax_error_does_not_block_model_call(self):
        self.module.write_text("def broken(:\n", encoding="utf-8")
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
        records = self.behavior_records(agent)
        self.assertEqual([rec["status"] for rec in records], ["expect_error"])
        self.assertNotIn("match", records[0])
        self.assertTrue(any(
            rec.get("kind") == "behavior_error" and "SyntaxError" in rec.get("error", "")
            for rec in self.journal_records(agent)
        ))

    def test_function_error_does_not_block_model_call(self):
        self.module.write_text(RAISING_MODULE, encoding="utf-8")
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
        self.assertEqual([rec["status"] for rec in self.behavior_records(agent)], ["expect_error"])
        self.assertTrue(any(
            rec.get("kind") == "behavior_error" and "ValueError: boom" in rec.get("error", "")
            for rec in self.journal_records(agent)
        ))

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
        records = self.behavior_records(agent)
        self.assertEqual([rec["status"] for rec in records], ["injected"])
        self.assertNotIn("match", records[0])

    def test_system_prompt_describes_behavior_step_hook(self):
        for enabled in (True, False):
            cfg.write_config(self.home, {"behavior_features": {"enabled": enabled}})
            prompt = prompts.system_prompt(self.home)
            self.assertNotIn("Behavior features", prompt)
            self.assertNotIn("register", prompt.lower())
            self.assertIn("agents/shared/behavior/", prompt)
            self.assertIn("from multi_freehand.runtime import behavior", prompt)
            self.assertIn("@behavior.bind", prompt)
            self.assertIn("only one function can be bound in total", prompt)
            self.assertIn("Only one function can be bound in total", prompt)
            self.assertIn("multi-freehand behavior reload", prompt)
            self.assertIn("single behavior function bound from the Python files in `agents/shared/behavior/`", prompt)
            self.assertIn("passing a bounded context dict", prompt)
            self.assertIn(
                "The context dict has three fields: `inputs` (delivered input descriptions so far this turn, "
                "falling back to message text), `descriptions` (all tool-call descriptions so far this turn), "
                "and `tool_results` (truncated results of tools from the latest completed step, empty if none).",
                prompt,
            )
            self.assertIn(
                "The behavior function accepts that dict and returns a list of expected behavior description "
                "strings, such as what the reply should do or which tool to call.",
                prompt,
            )
            self.assertNotIn("`type` and `description`", prompt)
            self.assertIn("At the end of the step, the expected behavior is removed.", prompt)
            self.assertNotIn("Your tools and their fields and usage are described in the tool definitions.", prompt)
            self.assertNotIn("Memory is the spiritual preservation", prompt)
            self.assertNotIn("empty reply is recommended", prompt)


class BehaviorBindingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "home"
        cfg.ensure_layout(self.home)
        self.module = self.home / "agents/shared/behavior/behavior_features.py"
        self.config = {"behavior_features": {"enabled": True}}
        self.context = {
            "inputs": ["查价格"],
            "descriptions": ["inspect price"],
            "tool_results": ["bash: tool-out"],
        }

    def expect(self):
        return behavior.expect_behavior(self.home, self.config, self.context)

    def test_expect_behavior_receives_context_copy_and_requires_dict(self):
        self.module.write_text(
            "from multi_freehand.runtime import behavior\n\n"
            "@behavior.bind\n"
            "def expect_behavior(context):\n"
            "    context['inputs'].append('mutated')\n"
            "    context['descriptions'].append('mutated')\n"
            "    context['tool_results'].append('mutated')\n"
            "    return ['ok']\n",
            encoding="utf-8",
        )
        context = {"inputs": ["查价格"], "descriptions": ["inspect price"], "tool_results": ["bash: tool-out"]}
        self.assertEqual(behavior.expect_behavior(self.home, self.config, context), (["ok"], None))
        self.assertEqual(
            context,
            {"inputs": ["查价格"], "descriptions": ["inspect price"], "tool_results": ["bash: tool-out"]},
        )
        output, error = behavior.expect_behavior(self.home, self.config, ["查价格"])
        self.assertIsNone(output)
        self.assertIn("dict", error)

    def test_bind_outside_loading_is_rejected(self):
        with self.assertRaises(RuntimeError):
            behavior.bind(lambda context: [])

    def test_second_bind_is_rejected(self):
        self.module.write_text(TWO_BIND_MODULE, encoding="utf-8")
        result = behavior.reload(self.home)
        self.assertFalse(result["ok"])
        self.assertIn("only one behavior function can be bound", result["error"])
        output, error = self.expect()
        self.assertIsNone(output)
        self.assertIn("only one behavior function can be bound", error)

    def test_second_bind_in_another_file_is_rejected(self):
        self.module.write_text(behavior_module("first"), encoding="utf-8")
        (self.module.parent / "second.py").write_text(behavior_module("second"), encoding="utf-8")
        result = behavior.reload(self.home)
        self.assertFalse(result["ok"])
        self.assertIn("only one behavior function can be bound", result["error"])

    def test_any_python_file_can_bind_the_function(self):
        self.module.unlink()
        custom = self.module.parent / "custom.py"
        custom.write_text(
            "from multi_freehand.runtime import behavior\n\n"
            "@behavior.bind\n"
            "def guide(context):\n"
            "    return ['custom']\n",
            encoding="utf-8",
        )
        result = behavior.reload(self.home)
        self.assertEqual(
            result,
            {"ok": True, "file": "agents/shared/behavior/custom.py", "function": "guide"},
        )
        self.assertEqual(self.expect(), (["custom"], None))

    def test_reload_applies_edits_only_after_explicit_reload(self):
        self.module.write_text(behavior_module("first"), encoding="utf-8")
        self.assertEqual(self.expect(), (["first"], None))
        self.module.write_text(behavior_module("second"), encoding="utf-8")
        self.assertEqual(self.expect(), (["first"], None))

        result = behavior.reload(self.home)
        self.assertEqual(
            result,
            {"ok": True, "file": "agents/shared/behavior/behavior_features.py", "function": "expect_behavior"},
        )
        self.assertEqual(self.expect(), (["second"], None))

    def test_failed_reload_keeps_old_binding(self):
        self.module.write_text(behavior_module("old"), encoding="utf-8")
        self.assertEqual(self.expect(), (["old"], None))

        self.module.write_text("def broken(:\n", encoding="utf-8")
        failed = behavior.reload(self.home)
        self.assertFalse(failed["ok"])
        self.assertIn("SyntaxError", failed["error"])
        self.assertEqual(self.expect(), (["old"], None))

        self.module.write_text(behavior_module("new"), encoding="utf-8")
        self.assertTrue(behavior.reload(self.home)["ok"])
        self.assertEqual(self.expect(), (["new"], None))

    def test_reload_rejects_no_binding_and_no_module(self):
        self.module.write_text("VALUE = 1\n", encoding="utf-8")
        result = behavior.reload(self.home)
        self.assertFalse(result["ok"])
        self.assertIn("no behavior function bound", result["error"])

        self.module.unlink()
        result = behavior.reload(self.home)
        self.assertFalse(result["ok"])
        self.assertIn("no behavior module found", result["error"])

    def test_runtime_settings_expose_behavior_switch(self):
        self.assertFalse(instance_api.runtime_settings_payload(self.home)["behaviorFeatures"]["enabled"])
        updated = instance_api.update_runtime_settings(self.home, {"behaviorFeatures": {"enabled": True}})
        self.assertTrue(updated["behaviorFeatures"]["enabled"])
        self.assertIs(cfg.read_config(self.home)["behavior_features"]["enabled"], True)

        cfg.write_config(self.home, {"behavior_features": True})
        self.assertTrue(instance_api.runtime_settings_payload(self.home)["behaviorFeatures"]["enabled"])
        updated = instance_api.update_runtime_settings(self.home, {"behaviorFeatures": {"enabled": False}})
        self.assertFalse(updated["behaviorFeatures"]["enabled"])
        self.assertIs(cfg.read_config(self.home)["behavior_features"]["enabled"], False)

        for bad in ({"enabled": "true"}, {"enabled": 1}, {"enabled": True, "extra": 1}):
            with self.assertRaises(ValueError):
                instance_api.update_runtime_settings(self.home, {"behaviorFeatures": bad})
        with self.assertRaises(ValueError):
            instance_api.update_runtime_settings(self.home, {"behaviorFeatures": True})

    def test_reload_action_and_cli(self):
        self.module.write_text(behavior_module("reloaded"), encoding="utf-8")
        result = control.dispatch(SimpleNamespace(home=self.home), {"action": "behavior_reload"})
        self.assertEqual(
            result,
            {"ok": True, "file": "agents/shared/behavior/behavior_features.py", "function": "expect_behavior"},
        )
        self.assertEqual(self.expect(), (["reloaded"], None))

        parser = cli.build_parser()
        args = cli.parse(parser, ["behavior", "reload"])
        with mock.patch.object(
            cli, "_post",
            return_value={"ok": True, "file": "agents/shared/behavior/behavior_features.py",
                          "function": "expect_behavior"},
        ) as post:
            self.assertEqual(args.func(args), 0)
        post.assert_called_once_with({"action": "behavior_reload"})

        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(cli, "_post", return_value={"ok": False, "error": "bad module"}):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = args.func(args)
        self.assertEqual(code, 1)
        self.assertIn("bad module", out.getvalue())
        self.assertIn("bad module", err.getvalue())


if __name__ == "__main__":
    unittest.main()
