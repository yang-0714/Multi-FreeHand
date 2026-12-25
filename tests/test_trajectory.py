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
            memory.graph.query.side_effect = [["first hint"], [], []]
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
            memory.graph.query.return_value = []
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
