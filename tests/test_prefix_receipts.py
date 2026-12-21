from __future__ import annotations

import json
import tempfile
import unittest
from unittest import mock
from pathlib import Path

from multi_freehand.runtime import agent as runtime_agent


class _Provider:
    def note(self, text):
        return {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": text}]}

    def user(self, parts):
        return {"type": "message", "role": "user", "content": parts}

    def tool_result(self, call_id, output):
        return {"type": "function_call_output", "call_id": call_id, "output": output}


class PrefixReceiptTests(unittest.TestCase):
    def test_verify_prefix_receipt_is_pure_and_distinguishes_bindings(self):
        verify = runtime_agent.verify_prefix_receipt
        base = {"prefixSha256": "a" * 64, "requestOrdinal": 1, "included": True}
        self.assertEqual(verify(base, True), "verified_in_first_request")
        self.assertEqual(verify({**base, "requestOrdinal": 2}, True), "verified_in_request")
        self.assertEqual(verify({**base, "included": False}, True), "prefix_not_in_request")
        self.assertEqual(verify(base, False), "request_failed")
        self.assertEqual(verify({**base, "prefixSha256": "b" * 64}, True), "verified_in_first_request")
        for malformed in (None, "", "a" * 63, "a" * 65, "g" * 64, 123):
            self.assertEqual(verify({**base, "prefixSha256": malformed}, True), "prefix_receipt_invalid")
        self.assertEqual(verify({"requestOrdinal": 0, "included": True}, True), "prefix_receipt_invalid")

    def make_agent(self):
        session = Path(tempfile.mkdtemp(prefix="prefix-receipt-"))
        agent = runtime_agent.Agent(session)
        agent.provider = _Provider()
        agent.meta["turn"] = 1
        return agent, session

    @staticmethod
    def journal(session):
        return [json.loads(line) for line in (session / "log" / "journal.jsonl").read_text().splitlines()]

    def send(self, agent, body):
        agent._trace_step = 1
        agent.sending(body, "input")
        agent._outcome(True, status="completed", output=[])

    def test_receipt_is_hash_only_and_binds_first_request(self):
        agent, session = self.make_agent()
        prefix = "[harness] turn prefix\\nSECRET_RUNTIME_CONTEXT"
        agent.append_turn_prefix(prefix, receipts=[{
            "hookId": "memory.CHAT_PREFIX.md", "sourceRevisionSha256": "a" * 64,
            "status": "selected", "contributionSha256": "b" * 64, "chars": 22,
        }])
        self.send(agent, {"model": "test", "input": [agent._turn_prefix_item]})
        rows = [r for r in self.journal(session) if r["kind"] == "turn_prefix_receipt"]
        self.assertEqual(rows[-1]["status"], "verified_in_first_request")
        self.assertEqual(rows[-1]["requestOrdinal"], 1)
        serialized = json.dumps(rows, ensure_ascii=False)
        self.assertNotIn("SECRET_RUNTIME_CONTEXT", serialized)
        self.assertNotIn(prefix, serialized)
        self.assertEqual(len(rows[-1]["prefixSha256"]), 64)
        self.assertEqual(rows[-1]["contributions"][0]["status"], "selected")

    def test_missing_prefix_is_not_verified(self):
        agent, session = self.make_agent()
        agent.append_turn_prefix("[harness] turn prefix\\nSECRET_RUNTIME_CONTEXT")
        self.send(agent, {"model": "test", "input": [{"type": "message", "content": "other"}]})
        rows = [r for r in self.journal(session) if r["kind"] == "turn_prefix_receipt"]
        self.assertEqual(rows[-1]["status"], "prefix_not_in_request")
        self.assertFalse(rows[-1]["included"])

    def test_failed_request_is_not_successful_receipt(self):
        agent, session = self.make_agent()
        prefix = "[harness] turn prefix\\nSECRET_RUNTIME_CONTEXT"
        agent.append_turn_prefix(prefix)
        agent._trace_step = 1
        agent.sending({"model": "test", "input": [agent._turn_prefix_item]}, "input")
        agent._outcome(False, status="error")
        rows = [r for r in self.journal(session) if r["kind"] == "turn_prefix_receipt"]
        self.assertEqual(rows[-1]["status"], "request_failed")
        self.assertNotIn("SECRET_RUNTIME_CONTEXT", json.dumps(rows))

    def test_changed_prefix_hash_does_not_match_old_request(self):
        agent, session = self.make_agent()
        agent.append_turn_prefix("[harness] turn prefix\\nOLD")
        old_hash = agent._turn_prefix_sha256
        agent.append_turn_prefix("[harness] turn prefix\\nNEW")
        self.send(agent, {"model": "test", "input": [agent._turn_prefix_item]})
        rows = [r for r in self.journal(session) if r["kind"] == "turn_prefix_receipt"]
        self.assertEqual(rows[-1]["status"], "verified_in_first_request")
        self.assertNotEqual(rows[-1]["prefixSha256"], old_hash)
        self.assertNotIn("OLD", json.dumps(rows))

    def test_empty_and_failed_file_receipts_have_distinct_status(self):
        from multi_freehand.runtime import plugins
        with tempfile.TemporaryDirectory() as root:
            memory, persona = Path(root) / "shared/plugins/memory", Path(root) / "shared/plugins/persona"
            memory.mkdir(parents=True)
            persona.mkdir(parents=True)
            (memory / "CHAT_PREFIX.md").write_text("")
            (persona / "CHAT_PREFIX.md").mkdir()
            with mock.patch.object(plugins.plugin_registry, "list_plugins", return_value=[
                {"id": "memory", "kind": "internal", "enabled": True, "path": Path(root) / "plugins/internal/memory"},
                {"id": "persona", "kind": "internal", "enabled": True, "path": Path(root) / "plugins/internal/persona"},
            ]):
                parts, receipts = plugins.turn_prefix_contribution_receipts(Path(root), {"id": "chat-x", "kind": "chat"}, "chat")
        self.assertEqual(parts, ["## plugin_context_unavailable\nCHAT_PREFIX.md 插件上下文未完整提供；不要把缺失内容当作已知事实。\n仅记录安全分类，原始错误不会进入模型上下文：\n- persona: unavailable"])
        self.assertEqual([item["status"] for item in receipts], ["empty", "error"])


if __name__ == "__main__":
    unittest.main()
