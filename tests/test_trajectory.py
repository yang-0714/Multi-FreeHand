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
            memory.graph.suggest.side_effect = [(["first hint"], ("ticket",)), ([], ()), ([], ())]
            agent.tool_bash = lambda args, _: args["command"]
            outputs = iter([
                [call("bash", command="A", description="alpha")],
                [call("bash", command="B", description="beta")],
                [call("bash", command="C", description="gamma")],
                [call("finish", steps=["1.8"], description="invalid")],
                [call("finish", steps=["1.1", "1.3", "1.1"], description="all done")],
                [call("finish", steps=["1.1"], description="second turn")],
            ])
            requests = []
            def model():
                requests.append("\n".join(map(item_text, agent.items)))
                agent.sending({"input": agent.items}, "input")
                return {"output": next(outputs), "status": "completed"}
            agent.call_model = model
            self.assertEqual(agent.run_turn(), ("done", "all done"))
            memory.enqueue.assert_called_once_with([("alpha", "A", "beta"), ("gamma", "C", "finish")])
            self.assertIn("first hint", requests[1])
            memory.graph.feedback.assert_called_once()
            self.assertEqual(memory.graph.feedback.call_args.args[:2], (("ticket",), ["beta"]))
            self.assertNotIn("first hint", requests[2])
            self.assertIn("retained tool step IDs", requests[4])
            self.assertEqual(agent.run_turn(), ("done", "second turn"))
            memory.enqueue.assert_called_once_with([("alpha", "A", "beta"), ("gamma", "C", "finish")])
            records = list(calltrace.Reader(agent.trace.dir).requests.values())
            self.assertEqual([(r["step"], r["visible_step"]) for r in (records[0],records[-1])],
                             [("1.1.1", "1.1"), ("1.2.1", "2.1")])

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
            self.assertEqual(agent.run_turn(), ("done", "first"))
            memory.enqueue.assert_called_once_with([("alpha", "A", "finish")])
            self.assertTrue(agent.meta["trajectory"][0]["saved"])
            self.assertEqual(agent.run_turn(), ("done", "second"))
            self.assertEqual(memory.enqueue.call_args_list[-1].args[0], [("beta", "B", "finish")])
            self.assertEqual(memory.enqueue.call_count, 2)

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
            steps = viewertrace.build_view(home)["steps"]["lines"][aid]
            self.assertEqual([(s["step"],s["visibleStep"]) for s in steps], [("1.1.1","1.1"),("2.1.2","1.1")])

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

    def test_new_message_hints_use_only_related_learned_decisions(self):
        import numpy as np
        from multi_freehand.runtime.memory import DEFAULTS
        from multi_freehand.runtime.memory_graph import Graph

        def encode(texts):
            return np.array([[0, 1] if t == "translation" else [1, 0] for t in texts], dtype="float32")

        with tempfile.TemporaryDirectory() as tmp:
            g = Graph(Path(tmp), encode)
            self.addCleanup(g.db.close)
            cfg = {**DEFAULTS, "neighbors": 1}
            g.insert([("open manual", "ok", "list files")] * 5)
            self.assertEqual(g.cases("question", cfg, learned_only=True), [])
            g.insert([("decision", "condition", "changed action")], learned=True)
            self.assertEqual([c["output"] for c in g.cases("question", cfg, learned_only=True)], ["changed action"])
            self.assertEqual(g.cases("translation", cfg, learned_only=True), [])
            g.forget(g.patterns("decision", cfg)[0]["id"])
            self.assertEqual(g.cases("question", cfg, learned_only=True), [])

    def test_learned_decision_is_available_through_delivery_but_not_retained(self):
        with tempfile.TemporaryDirectory() as tmp, patch("multi_freehand.runtime.memory.service") as service:
            agent = Agent(Path(tmp))
            agent.save_transcript()
            graph = service.return_value.graph
            graph.cases.return_value = [dict(input="compare", tool_result="fixed palette", output="retain its members")]
            graph.suggest.return_value = ([], ())
            agent.incoming_situations[("channel:local:default:viewer", "a")] = ["new question"]
            agent.tool_bash = lambda *_: "ok"
            outputs = iter(([call("bash", command="pwd", description="inspect")],
                            [call("finish", steps=[], description="done")]))
            seen = []
            def model():
                seen.append("retain its members" in "\n".join(map(item_text, agent.items)))
                return {"output": next(outputs), "status": "completed"}
            agent.call_model = model
            self.assertEqual(agent.run_turn(), ("done", "done"))
            self.assertEqual(seen, [True, True])
            self.assertNotIn("retain its members", "\n".join(map(item_text, agent.items)))
            self.assertEqual(graph.cases.call_count, 1)

    def test_batch_recall_keeps_distinct_conversations_and_split_messages(self):
        from unittest.mock import Mock
        from multi_freehand.runtime import memory
        from multi_freehand.runtime.worker import Worker
        target = "channel:local:default:viewer"
        with tempfile.TemporaryDirectory() as tmp, patch.object(memory, "service") as service:
            agent = Agent(Path(tmp))
            w = Worker(Mock(), {"id": "chat-local-default", "kind": "chat"})
            graph = service.return_value.graph
            graph.cases.side_effect = lambda text, *_, **kw: [dict(input="check", tool_result=text, output="decision")]
            for cid, text in (("warehouse","closed box"), ("editor","verbatim quote"), ("warehouse","three items")):
                w._append_delivery(agent, dict(source=target, message=dict(text=text, conversation_id=cid)))
            agent._step_context([], memory.DEFAULTS)
            self.assertEqual(set(agent.learned_reply_checks), {(target,"warehouse"), (target,"editor")})
            self.assertCountEqual([c.args[0] for c in graph.cases.call_args_list], ["closed box\nthree items", "verbatim quote"])
            hints = [b["text"] for b in agent.turn_blocks if b["kind"] == "learned"]
            self.assertTrue(any("warehouse" in h and "closed box" in h and "verbatim quote" not in h for h in hints))
            self.assertTrue(any("editor" in h and "verbatim quote" in h and "closed box" not in h for h in hints))

    def test_reviewed_reply_is_sent_once_to_its_own_conversation(self):
        from unittest.mock import Mock
        from types import SimpleNamespace
        from multi_freehand.runtime.worker import Worker

        router = Mock()
        router.send.return_value = {"ok": True}
        router.turn_pending_expects.return_value = []
        w = Worker(router, {"id": "chat-local-default", "kind": "chat"})
        target = "channel:local:default:viewer"
        w._agent = SimpleNamespace(_trace_step="1.1.1", learned_reply_checks={(target, "a"): None})
        def reply(cid, text):
            return w._tool_message(dict(source=w.address, target=target, message=dict(conversation_id=cid, text=text)), 1)
        for _ in range(2):
            self.assertIn("nothing was sent", reply("a", "draft"))
        router.send.assert_not_called()
        self.assertTrue(w._before_turn_end(w._agent, ""))
        self.assertTrue(json.loads(reply("b", "other"))["ok"])
        self.assertTrue(w._before_turn_end(w._agent, ""))
        w._agent._trace_step = "1.1.2"
        self.assertTrue(json.loads(reply("a", "checked"))["ok"])
        self.assertIsNone(w._before_turn_end(w._agent, ""))
        self.assertEqual([c.args[0]["message"]["text"] for c in router.send.call_args_list], ["other", "checked"])

    def test_no_delivery_reminder_targets_original_chat_but_allows_silent_finish(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from multi_freehand.runtime.worker import Worker
        router = Mock()
        router.turn_pending_expects.return_value = []
        w = Worker(router, {"id": "chat-local-default", "kind": "chat"})
        a = SimpleNamespace(learned_reply_checks={("channel:local:default:viewer","correct-id"):None},
                            unanswered_reminders=set())
        self.assertIn("correct-id", w._before_turn_end(a, ""))
        self.assertIsNone(w._before_turn_end(a, ""))
        router.send.assert_not_called()
