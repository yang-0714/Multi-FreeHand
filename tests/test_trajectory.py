import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from multi_freehand.runtime.agent import Agent, item_text


def call(name, **args):
    return {"type": "function_call", "name": name, "call_id": args["description"],
            "arguments": json.dumps(args)}


class TrajectoryTests(unittest.TestCase):
    def test_space_warning_at_step_start_on_crossing_even_with_status_hidden(self):
        with tempfile.TemporaryDirectory() as tmp:
            agent = Agent(Path(tmp))
            agent.cfg.update(status_line=False, memory={"enabled": False})
            samples = iter([8, 8.1, 9, 7, 8.2, 9])
            agent.instance_space = lambda _: (next(samples), 10)
            agent.tool_bash = lambda *_: "done"
            seen = []
            def model():
                hints = [item_text(item) for item in agent.items if "Instance space exceeds" in item_text(item)]
                seen.append(hints)
                action = (call("finish", steps=[], description="done") if len(seen) >= 5
                          else call("bash", command="pwd", description=f"inspect {len(seen)}"))
                return {"status": "completed", "output": [action]}
            agent.call_model = model
            for _ in range(2):
                self.assertEqual(agent.run_turn(), ("done", "done"))
            self.assertEqual(list(map(len, seen)), [0, 1, 0, 0, 1, 1])
            self.assertIn("8.10 / 10.00 GiB", seen[1][0])
            self.assertIn("shared files", seen[1][0])

    def test_only_finish_ends_turn(self):
        with tempfile.TemporaryDirectory() as tmp:
            agent = Agent(Path(tmp))
            agent.save_transcript()
            outputs = iter([
                [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "obsolete"}]}],
                [call("finish", steps=[], description="denied")],
                [call("bash", command="pwd", description="inspect directory")],
                [call("finish", steps=["1.3"], description="directory verified")],
            ])
            seen = []
            def model():
                seen.append("\n".join(item_text(it) for it in agent.items))
                return {"output": next(outputs), "status": "completed"}
            agent.call_model = model
            agent.tool_bash = lambda *args: "workspace"
            agent.before_turn_end = lambda *_: "[harness] pending expect" if len(seen) == 2 else None
            agent.cfg["memory"] = {"enabled": False}
            self.assertEqual(agent.run_turn(), ("done", "directory verified"))
            self.assertNotIn("obsolete", seen[1])
            self.assertIn("finish", seen[1])
            self.assertIn("pending expect", seen[2])
            self.assertIn("1.4", seen[3])

    def test_selected_steps_are_independent_and_notes_are_temporary(self):
        from multi_freehand.runtime import calltrace
        with tempfile.TemporaryDirectory() as tmp, patch("multi_freehand.runtime.memory.service") as service:
            agent = Agent(Path(tmp))
            agent.save_transcript()
            memory = service.return_value
            memory.graph.suggest.side_effect = [(["first hint"], ("ticket",)), ([], ()), ([], ()), ([], ())]
            memory.graph.feedback.return_value = .84
            (Path(tmp) / "config.json").write_text(json.dumps({
                "budget": {"usdToCny": 6.5}, "pricing_per_token": {"input": .0001}
            }))
            agent.load_config()
            agent.tool_bash = lambda args, _: args["command"]
            outputs = iter([
                [call("bash", command="A", description="alpha")],
                [call("bash", command="B", description="beta")],
                [call("bash", command="C", description="gamma")],
                [call("finish", steps=["1.8"], description="invalid")],
                [call("finish", steps=["1.1", "1.2", "1.3", "1.1"], description="all done")],
                [call("finish", steps=["1.1"], description="second turn")],
            ])
            requests = []
            from multi_freehand.runtime.worker import Worker
            from unittest.mock import Mock
            worker = Worker(Mock(), {"id": "chat-local-default", "kind": "chat"})
            def deliver(_):
                messages = [("start", "initial request"), ("clarify", "additional condition")]
                if len(requests) < len(messages):
                    description, body = messages[len(requests)]
                    worker._append_delivery(agent, {"source": "channel:local:default:viewer",
                                                    "description": description, "message": {"text": body}})
            agent.before_step = deliver
            def model():
                requests.append("\n".join(map(item_text, agent.items)))
                agent.sending({"input": agent.items}, "input")
                return {"output": next(outputs), "status": "completed",
                        "usage": {"input_tokens": 100 * len(requests), "output_tokens": 5}}
            agent.call_model = model
            self.assertEqual(agent.run_turn(), ("done", "all done"))
            samples = [("start", "initial request", "alpha"),
                       ("alpha\nclarify", "A\nadditional condition", "beta"),
                       ("beta", "B", "gamma")]
            queries = [c.args[0] for c in memory.graph.suggest.call_args_list]
            self.assertEqual(queries, [[s[:2]] for s in samples] + [[("gamma", "C")]])
            memory.enqueue.assert_called_once_with(samples)
            self.assertIn("first hint", requests[0])
            memory.graph.feedback.assert_called_once()
            self.assertEqual(memory.graph.feedback.call_args.args[:2], (("ticket",), ["alpha"]))
            self.assertTrue(all("first hint" not in request for request in requests[1:]))
            self.assertIn("[harness] step 1.1", requests[1])
            self.assertIn("[harness] step 1.2", requests[1])
            self.assertIn("Unknown step '1.8'. Available: 1.1, 1.2, 1.3. Retry with valid IDs or [].", requests[4])
            self.assertEqual(agent.run_turn(), ("done", "second turn"))
            self.assertNotIn("[harness] step 1.", requests[-1])
            self.assertIn("[harness] step 2.1", requests[-1])
            memory.enqueue.assert_called_once_with(samples)
            self.assertEqual(memory.graph.suggest.call_count, 4)
            reader = calltrace.Reader(agent.trace.dir)
            records = list(reader.requests.values())
            first, second = [[item_text(reader.blobs[h]) for h in record["hints"]] for record in records[:2]]
            self.assertEqual(len(first), 2)
            self.assertNotIn("Possible actions", first[0])
            self.assertEqual(first[1], "Possible actions inferred from past experience:\nfirst hint")
            self.assertEqual(len(second), 1)
            self.assertEqual(first[0], "[harness] step 1.1")
            self.assertNotIn("1.1 completed", requests[0])
            self.assertIn("1.1 completed", requests[1])
            self.assertIn("memory: 1 path | best match: 0.84", requests[1])
            statuses = [n for n in reader.notes if n["kind"] == "step_status"]
            self.assertEqual([n["step"] for n in statuses], [r["step"] for r in records])
            self.assertIn("memory: no match", statuses[1]["text"])
            self.assertIn("in 200 (cached 0) out 5", statuses[1]["text"])
            self.assertNotIn("total in", statuses[1]["text"])
            self.assertIn("step cost: ¥0.1300", statuses[1]["text"])
            self.assertNotIn("total cost:", statuses[1]["text"])
            self.assertNotIn("session elapsed:", statuses[1]["text"])
            self.assertIn("step 1.5 completed", statuses[4]["text"])
            self.assertIn("skipped (no input)", statuses[-1]["text"])
            self.assertEqual([(r["step"], r["visible_step"]) for r in (records[0],records[-1])],
                             [("1.1.1", "1.1"), ("1.2.1", "2.1")])

    def test_query_error_is_not_a_miss_and_hidden_status_preserves_suggestions(self):
        from multi_freehand.runtime import calltrace
        with tempfile.TemporaryDirectory() as tmp, patch("multi_freehand.runtime.memory.service") as service:
            agent = Agent(Path(tmp))
            graph = service.return_value.graph
            graph.suggest.side_effect = [ValueError("encoder unavailable"), (["check"], ("ticket",))]
            def model():
                agent.sending({"input": agent.items}, "input")
                return {"status": "completed", "output": [call("finish", steps=[], description="checked")]}
            agent.call_model = model
            for show in (True, False):
                agent.cfg["status_line"] = show
                agent.incoming_observations.append(("inspect", "ready"))
                self.assertEqual(agent.run_turn(), ("done", "checked"))
            reader = calltrace.Reader(agent.trace.dir)
            statuses = [n for n in reader.notes if n["kind"] == "step_status"]
            self.assertEqual(len(statuses), 1)
            self.assertIn("memory: query error", statuses[0]["text"])
            body = str(reader.body(max(reader.requests)))
            self.assertIn("[harness] step 2.1", body)
            self.assertIn("Possible actions inferred", body)
            graph.feedback.assert_called_once()

    def test_finish_skips_steps_already_saved_to_memory(self):
        with tempfile.TemporaryDirectory() as tmp, patch("multi_freehand.runtime.memory.service") as service:
            agent = Agent(Path(tmp))
            agent.save_transcript()
            memory = service.return_value
            memory.graph.suggest.return_value = ([], ())
            agent.tool_bash = lambda args, _: args["command"]
            outputs = iter([
                [call("bash", command="A", description="alpha")],
                [call("finish", steps=["1.1"], description="first")],
                [call("bash", command="B", description="beta")],
                [call("finish", steps=["1.1", "2.1"], description="second")],
            ])
            agent.call_model = lambda: {"status": "completed", "output": next(outputs)}
            agent.incoming_observations.append(("first request", "one"))
            self.assertEqual(agent.run_turn(), ("done", "first"))
            memory.enqueue.assert_called_once_with([("first request", "one", "alpha")])
            self.assertTrue(agent.meta["trajectory"][0]["saved"])
            agent.incoming_observations.append(("second request", "two"))
            self.assertEqual(agent.run_turn(), ("done", "second"))
            self.assertEqual(memory.enqueue.call_args_list[-1].args[0], [("second request", "two", "beta")])
            self.assertEqual(memory.enqueue.call_count, 2)

    def test_live_steering_changes_the_condition_for_parallel_actions(self):
        with tempfile.TemporaryDirectory() as tmp, patch("multi_freehand.runtime.memory.service") as service:
            agent = Agent(Path(tmp))
            agent.save_transcript()
            agent.incoming_observations.append(("start", "initial request"))
            agent.tool_bash = lambda args, _: args["command"]
            mem = service.return_value
            mem.graph.suggest.side_effect = [(["old suggestion"], ("old",)), ([], ())]
            responses = iter([
                {"_steered": ["new constraint"], "output": [call("bash", command="A", description="alpha"),
                                                           call("bash", command="B", description="beta")]},
                {"output": [call("finish", steps=["1.1"], description="done")]},
            ])
            agent.call_model = lambda: {"status": "completed", **next(responses)}
            self.assertEqual(agent.run_turn(), ("done", "done"))
            mem.enqueue.assert_called_once_with([("start\nnew constraint", "initial request\nnew constraint", action)
                                                 for action in ("alpha", "beta")])
            self.assertEqual([c.args[0] for c in mem.graph.suggest.call_args_list],
                             [[("start", "initial request")], [("alpha\nbeta", "A\nB")]])
            mem.graph.feedback.assert_not_called()

    def test_compaction_references_only_retained_pairs(self):
        with tempfile.TemporaryDirectory() as tmp:
            agent = Agent(Path(tmp))
            agent.cfg["memory"] = {"enabled": False}
            agent.save_transcript()
            agent.tool_bash = lambda args, _: args["command"]
            outputs = iter([[call("bash", command=n, description=n)] for n in ("one", "two")] +
                           [[call("finish", steps=["1.1"], description="done")]])
            def compact():
                if agent.meta["turn"] == 3:
                    agent.items[:] = [item for item in agent.items if item.get("call_id") != "one"]
                    from multi_freehand.runtime import trajectory
                    trajectory.rebase(agent.meta, agent._visible_steps())
            agent.compact_context = compact
            seen = []
            def model():
                seen.append((agent._trace_step, agent._visible_step, item_text(agent.items[-1])))
                return {"status": "completed", "output": next(outputs)}
            agent.call_model = model
            self.assertEqual(agent.run_turn(), ("done", "done"))
            self.assertEqual(seen[-1][:2], ("2.1.3", "1.2"))

    def test_viewer_separates_reused_visible_steps_after_compaction(self):
        from multi_freehand.runtime import config, calltrace, viewertrace
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            aid = "chat-local-example"
            config.write_agent_record(home, {"id": aid, "kind": "chat", "channel": "local",
                                             "title": "example", "created_at": 1})
            writer = calltrace.Trace(calltrace.trace_dir(config.session_dir(home, aid)))
            for key in ("1.1.1", "2.1.2"):
                n = writer.request({"model": "model", "input": []}, "input", 1, step=key, visible_step="1.1")
                writer.response(n, True, output=[])
                writer.note(n, "step_status", step=key, text="finished " + key)
            steps = viewertrace.build_view(home)["steps"]["lines"][aid]
            self.assertEqual([(s["step"],s["visibleStep"]) for s in steps], [("1.1.1","1.1"),("2.1.2","1.1")])
            for step in steps:
                ctx = viewertrace.step_context(home, aid, step["id"])["context"]
                self.assertEqual(ctx["stepSegments"][-1]["content"][0]["text"], "finished " + step["step"])

    def test_finish_enqueue_does_not_wait_for_encoder(self):
        from threading import Event
        import numpy as np
        from multi_freehand.runtime.memory import Memory
        from multi_freehand.runtime import retention
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            started, release = Event(), Event()
            def encode(texts):
                started.set()
                if not release.wait(3):
                    raise AssertionError("encode blocked the caller")
                return np.ones((len(texts), 1), dtype="float32")
            with patch("multi_freehand.runtime.memory.plugin_encoder", return_value=encode):
                mem = Memory(home)
                try:
                    mem.enqueue([("inspect", "ok", "finish")])
                    self.assertTrue(started.wait(2))
                    with patch.object(mem.pool, "submit", wraps=mem.pool.submit) as submit:
                        for i in range(5):
                            mem.enqueue([(str(i), "ok", "finish")])
                        submit.assert_not_called()
                    with mem.graph.lock:
                        self.assertEqual(mem.graph.db.execute("SELECT count(*) FROM edges").fetchone(), (0,))
                finally:
                    release.set()
                    mem.pool.shutdown()
                stored = mem.graph.db.execute("SELECT input FROM edges ORDER BY id").fetchall()
                self.assertEqual(stored, [(x,) for x in ("inspect", "0", "1", "2", "3", "4")])
                self.assertIsNone(mem.graph.next_job())
                with patch("multi_freehand.runtime.memory.service", return_value=mem):
                    import time
                    retention.cleanup(home, now=time.time() + 31 * 86400)
                self.assertEqual(mem.graph.db.execute("SELECT count(*) FROM edges").fetchone(), (0,))
                mem.graph.db.close()

    def test_failed_ack_rolls_back_edges_and_job_resumes_on_restart(self):
        from multi_freehand.runtime.memory import Memory
        from multi_freehand.runtime.memory_graph import Graph
        import numpy as np
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            graph = Graph(home / "states/memory", None)
            graph.enqueue([("inspect", "ok", "finish")])
            graph.db.execute("""CREATE TRIGGER interrupt_ack BEFORE DELETE ON pending
                                BEGIN SELECT RAISE(ABORT, 'interrupted'); END""")
            graph.db.close()
            encode = lambda texts: np.ones((len(texts), 1), dtype="float32")
            with patch("multi_freehand.runtime.memory.plugin_encoder", return_value=encode):
                with self.assertLogs("multi_freehand.runtime.memory", level="ERROR"):
                    first = Memory(home)
                    first.pool.shutdown()
                self.assertEqual(first.graph.db.execute("SELECT count(*) FROM edges").fetchone(), (0,))
                self.assertIsNotNone(first.graph.next_job())
                first.graph.db.execute("DROP TRIGGER interrupt_ack")
                first.graph.db.close()
                second = Memory(home)
                second.pool.shutdown()
                self.assertIsNone(second.graph.next_job())
                self.assertEqual(second.graph.db.execute("SELECT output FROM edges").fetchall(), [("finish",)])
                second.graph.db.close()

    def test_memory_branches_and_ttl(self):
        import numpy as np
        from multi_freehand.runtime.memory import DEFAULTS
        from multi_freehand.runtime.memory_graph import Graph
        v = {word: np.eye(7, dtype="float32")[i] for i, word in
             enumerate(("debug", "html", "404", "find", "inspect", "url", "decode"))}
        with tempfile.TemporaryDirectory() as tmp:
            g = Graph(Path(tmp), lambda texts: np.stack([v[t] for t in texts]))
            self.addCleanup(g.db.close)
            with patch("time.time", return_value=100.0):
                g.insert([("debug","html","find"),("debug","404","inspect"),("find","url","decode")])
                paths = g.query("debug", "html", {**DEFAULTS, "width": 1})
                self.assertEqual(paths, ["find → decode"])
                suggestions, _ = g.suggest([("debug", "html")], {**DEFAULTS, "width": 1})
                self.assertEqual(suggestions, ["find->decode"])
            with patch("time.time", return_value=100.0 + 31 * 86400):
                self.assertEqual(g.query("debug", "html", DEFAULTS), [])

    def test_completed_node_names_and_directed_hops(self):
        import numpy as np
        from multi_freehand.runtime.memory import DEFAULTS
        from multi_freehand.runtime.memory_graph import Graph
        groups = [("查书",), ("按作者核对这本书", "按作者核对候选书籍", "按作者核对同名书"),
                  ("阅读目录",), ("无关起点",), ("结束检查",), ("成功",)]
        vectors = {t: np.eye(len(groups), dtype="float32")[i] for i, group in enumerate(groups) for t in group}
        with tempfile.TemporaryDirectory() as tmp:
            g = Graph(Path(tmp), lambda texts: np.stack([vectors[t] for t in texts]))
            self.addCleanup(g.db.close)
            g.insert([("查书", "成功", "按作者核对这本书"),
                      ("按作者核对候选书籍", "成功", "阅读目录"),
                      ("按作者核对同名书", "成功", "结束检查"),
                      ("无关起点", "成功", "按作者核对这本书")])
            self.assertEqual(g.query("查书", "成功", {**DEFAULTS, "depth": 1}), ["按作者核对"])
            self.assertEqual(set(g.query("查书", "成功", DEFAULTS)),
                             {"按作者核对 → 阅读目录", "按作者核对 → 结束检查"})
            self.assertEqual(g.query("阅读目录", "成功", DEFAULTS), [])

    def test_similar_cases_rank_observations_and_only_renew_returned_records(self):
        import numpy as np
        from multi_freehand.runtime.memory import DEFAULTS
        from multi_freehand.runtime.memory_graph import Graph

        def encode(texts):
            return np.array([[1, 0] if t in ("new situation", "matching condition") else [0, 1]
                             for t in texts], dtype="float32")

        with tempfile.TemporaryDirectory() as tmp:
            g = Graph(Path(tmp), encode)
            self.addCleanup(g.db.close)
            with patch("time.time", return_value=0):
                g.insert([("same action", "other condition", str(i)) for i in range(6)]
                         + [("same action", "matching condition", "alternative")])
            with patch("time.time", return_value=20 * 86400):
                self.assertEqual(g.query("new situation", "matching condition", DEFAULTS), [])
                hits = g.cases("new situation", DEFAULTS)
                self.assertEqual(len(hits), 5)
                self.assertEqual(hits[0]["output"], "alternative")
            with patch("time.time", return_value=31 * 86400):
                self.assertEqual({e["output"] for e in g.patterns("same action", DEFAULTS)},
                                 {e["output"] for e in hits})

    def test_channel_delivery_does_not_recall_cases_or_delay_reply(self):
        from unittest.mock import Mock
        from multi_freehand.runtime import memory
        from multi_freehand.runtime.worker import Worker
        with tempfile.TemporaryDirectory() as tmp, patch.object(memory, "service") as service:
            agent = Agent(Path(tmp))
            router = Mock()
            router.send.return_value = {"ok": True}
            router.turn_pending_expects.return_value = []
            worker = Worker(router, {"id": "chat-local-default", "kind": "chat"})
            target = "channel:local:default:viewer"
            worker._append_delivery(agent, dict(source=target, description="ask for help",
                                                message=dict(text="question", conversation_id="a")))
            service.return_value.graph.suggest.return_value = ([], ())
            agent._step_context(agent.incoming_observations, memory.DEFAULTS)
            service.return_value.graph.suggest.assert_called_once_with([("ask for help", "question")], memory.DEFAULTS)
            service.return_value.graph.cases.assert_not_called()
            result = worker._tool_message(dict(source=worker.address, target=target, message=dict(text="answer")), 1)
            self.assertTrue(json.loads(result)["ok"])
            self.assertEqual(router.send.call_args.args[0]["message"]["conversation_id"], "a")
            self.assertIsNone(worker._before_turn_end(agent, ""))
