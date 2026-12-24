"""真实渠道契约；平台边界用受控客户端，浏览器另做本地页面集成测试。"""
import copy
import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tests.test_boss_job import boss


class BossLiveTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, {"MULTI_FREEHAND_HOME": self.tmp.name})
        self.env.start()
        self.ctx = SimpleNamespace(agent={"channel": "boss", "account": "a"}, config={}, turn=None)
        self.client = Mock()
        self.item = {"bossId": "b1", "jobId": "j1", "bossName": "同名HR", "unreadCount": 2,
                     "lastMsgId": "m2", "lastTS": 2}
        self.client.inbox.return_value = {"items": [self.item], "hasMore": False}
        self.messages = [{"id": "m1", "sender": "hr", "text": "旧消息", "time": "1"},
                         {"id": "m2", "sender": "me", "text": "自己的消息", "time": "2"}]
        self.client.thread.side_effect = lambda *_: {"messages": copy.deepcopy(self.messages)}

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def receipt(self, channel, account, peer, raw, **kw):
        return {"delivered": "agent", "id": "q1", "agent": "chat-a", "chat": "chat-a",
                "source": f"channel:{channel}:{account}:{peer}"}

    def test_send_requires_exact_target_and_reuses_unknown_receipt(self):
        state = {}
        with patch.object(boss, "client_for", return_value=self.client):
            with self.assertRaisesRegex(ValueError, "target"):
                boss.execute("send", {"text": "hello"}, state, self.ctx)
            self.client.send.return_value = {"clicked": True}
            args = {"target": "dm:b1:j1", "text": "hello", "idempotencyKey": "once"}
            first = boss.execute("send", args, state, self.ctx)
            second = boss.execute("send", args, state, self.ctx)
        self.assertEqual(first["sent"], "unknown")
        self.assertTrue(second["replayBlocked"])
        self.client.send.assert_called_once_with("b1", "j1", "hello")

    def test_confirmed_send_has_platform_message_id_and_account_scoping(self):
        state = {}
        self.client.send.return_value = {"messageId": "server-1"}
        with patch.object(boss, "client_for", return_value=self.client):
            for account in ("a", "b"):
                result = boss.execute("send", {"account": account, "target": "dm:b1:j1",
                    "text": "hello", "idempotencyKey": "same-key"}, state, self.ctx)
                self.assertIs(result["sent"], True)
        self.assertEqual(self.client.send.call_count, 2)

    def test_unknown_send_holds_different_request_until_explicit_resume(self):
        state = {}
        self.client.send.return_value = {}
        with patch.object(boss, "client_for", return_value=self.client):
            args = {"target": "dm:b1:j1", "text": "hello"}
            boss.execute("send", args, state, self.ctx)
            state = boss.c.load_state(boss.PDIR, boss.SEED)
            blocked = boss.execute("send", {**args, "text": "next"}, state, self.ctx)
            self.assertIs(blocked["sent"], False)
            self.client.send.assert_called_once()
            with self.assertRaises(ValueError):
                boss.execute("resume", {}, state, self.ctx)
            boss.execute("resume", {"acknowledgeUnknown": True}, state, self.ctx)
            boss.execute("send", {**args, "text": "next"}, state, self.ctx)
        self.assertEqual(self.client.send.call_count, 2)

    def test_send_rejects_attachments_and_wrong_account_before_browser(self):
        self.client.send.return_value = {}
        with patch.object(boss, "client_for", return_value=self.client):
            for extra in ({"image": "file.png"}, {"file": "resume.pdf"},
                          {"target": "channel:boss:other:dm:b1:j1"}):
                with self.subTest(extra=extra), self.assertRaises(ValueError):
                    boss.execute("send", {"target": "dm:b1:j1", "text": "hello", **extra}, {}, self.ctx)
        self.client.send.assert_not_called()

    def test_unread_replay_only_replays_last_unread_inbound(self):
        state = {}
        self.item["unreadCount"] = 1
        self.messages.append({"id": "m3", "sender": "hr", "text": "未读", "time": "3"})
        with patch.object(boss, "client_for", return_value=self.client), \
             patch.object(boss.c, "ensure_chat_receive", side_effect=self.receipt) as receive, \
             patch.object(boss.delivery, "archive"):
            boss._poll_live("a", {"poll": {"replayUnread": True}}, state)
        receive.assert_called_once()
        self.assertEqual(receive.call_args.args[3]["text"], "未读")
        self.assertEqual(receive.call_args.kwargs["description"], "未读")

    def test_empty_page_does_not_replay_old_messages_and_pagination_advances(self):
        state = {}
        with patch.object(boss, "client_for", return_value=self.client):
            self.client.inbox.return_value["hasMore"] = True
            self.assertEqual(boss._poll_live("a", {}, state)["nextPage"], 2)
            self.client.inbox.return_value = {"items": [], "hasMore": False}
            self.assertEqual(boss._poll_live("a", {}, state)["nextPage"], 1)
        self.assertTrue(state["liveAccounts"]["a"]["initialized"])

    def test_temporary_live_poll_failure_does_not_permanently_disable_login(self):
        def stop(_):
            raise KeyboardInterrupt
        with patch.object(boss, "_automatic_enabled", return_value=True), \
             patch.object(boss, "_poll_once", side_effect=ValueError("扫码登录进行中")), \
             patch.object(boss.signal, "signal"), \
             patch.object(boss.time, "sleep", side_effect=stop):
            with self.assertRaises(KeyboardInterrupt):
                boss.listen("a", {})
        self.assertNotIn("a", boss.c.load_state(boss.PDIR, boss.SEED).get("syncDisabledAccounts", {}))

    def test_poll_baselines_then_delivers_all_new_inbound_only_once(self):
        state = {}
        with patch.object(boss, "client_for", return_value=self.client), \
             patch.object(boss.c, "ensure_chat_receive", side_effect=self.receipt) as receive, \
             patch.object(boss.delivery, "archive"):
            self.assertTrue(boss._poll_live("a", {}, state)["baseline"])
            receive.assert_not_called()
            self.client.thread.assert_not_called()
            self.messages += [{"id": "m3", "sender": "hr", "text": "第一条", "time": "3"},
                              {"id": "m4", "sender": "hr", "text": "第二条", "time": "4"},
                              {"id": "m5", "sender": "system", "text": "系统", "time": "5"}]
            self.item.update({"lastMsgId": "m5", "lastTS": 5})
            self.assertEqual(boss._poll_live("a", {}, state)["received"], 2)
            self.assertEqual(boss._poll_live("a", {}, state)["received"], 0)
        self.assertEqual(self.client.thread.call_count, 1)
        self.assertEqual(receive.call_count, 2)
        self.assertEqual(receive.call_args.args[2], "dm:b1:j1")
        self.assertEqual(receive.call_args.args[3]["text"], "第二条")

    def test_unchanged_inbox_skips_thread_and_changed_inbox_reads_new_only(self):
        state = {}
        with patch.object(boss, "client_for", return_value=self.client), \
             patch.object(boss.c, "ensure_chat_receive", side_effect=self.receipt) as receive, \
             patch.object(boss.delivery, "archive"):
            boss._poll_live("a", {}, state)
            self.client.thread.assert_not_called()
            self.item.update({"lastMsgId": "m3", "lastTS": 3})
            self.messages.append({"id": "m3", "sender": "hr", "text": "新消息", "time": "3"})
            result = boss._poll_live("a", {}, state)
            self.assertEqual(result["received"], 1)
            self.assertEqual(self.client.thread.call_count, 1)
            self.assertEqual(receive.call_args.args[3]["text"], "新消息")

    def test_poll_unknown_holds_account_and_does_not_redeliver_after_restart(self):
        state = {}
        with patch.object(boss, "client_for", return_value=self.client), \
             patch.object(boss.c, "ensure_chat_receive", return_value={}) as receive, \
             patch.object(boss.delivery, "archive"):
            result = boss._poll_live("a", {"poll": {"replayUnread": True}}, state)
            self.assertTrue(result["paused"])
            reloaded = boss.c.load_state(boss.PDIR, boss.SEED)
            self.assertTrue(boss._poll_live("a", {}, reloaded)["paused"])
        receive.assert_called_once()

    def test_delivery_none_archives_without_queue_and_accounts_are_independent(self):
        state = {}
        with patch.object(boss, "client_for", return_value=self.client), \
             patch.object(boss.delivery, "sender_rule", return_value="none"), \
             patch.object(boss.delivery, "archive") as archive, \
             patch.object(boss.c, "ensure_chat_receive") as receive:
            self.assertEqual(boss._poll_live("a", {"poll": {"replayUnread": True}}, state)["received"], 0)
            self.assertTrue(boss._poll_live("b", {}, state)["baseline"])
        receive.assert_not_called()
        archive.assert_called_once()

    def test_security_verification_pauses_polling_until_verify_succeeds(self):
        state = {}
        self.client.inbox.side_effect = boss.c.HttpError(
            "Boss 拒绝会话列表请求（code=36：您的账户存在异常行为.）；请在账号浏览器完成 Boss 安全验证后重试",
            rejected=True)
        with patch.object(boss, "client_for", return_value=self.client):
            first = boss._poll_live("a", {}, state)
            self.assertTrue(first["paused"])
            self.assertTrue(first["blocked"])
            self.client.inbox.assert_called_once()
            second = boss._poll_live("a", {}, state)
            self.assertTrue(second["blocked"])
            self.client.inbox.assert_called_once()
            self.client.verify.return_value = {"ok": True, "name": "账号"}
            self.assertTrue(boss.execute("verify", {}, state, self.ctx)["ok"])
            self.client.inbox.side_effect = None
            self.client.inbox.return_value = {"items": [self.item], "hasMore": False}
            self.assertTrue(boss._poll_live("a", {}, state)["baseline"])
        self.assertEqual(self.client.inbox.call_count, 2)

    def test_send_interval_is_enforced_by_account_policy(self):
        self.ctx.config = {"accounts": {"a": {"safety": {
            "maxDailySends": 5, "minSendIntervalMs": 60000, "maxSendIntervalMs": 60000}}}}
        state = {}
        self.client.send.return_value = {"messageId": "server-1"}
        with patch.object(boss, "client_for", return_value=self.client):
            first = boss.execute("send", {"target": "dm:b1:j1", "text": "hello"}, state, self.ctx)
            self.assertIs(first["sent"], True)
            with self.assertRaisesRegex(boss.c.HttpError, "过于频繁"):
                boss.execute("send", {"target": "dm:b1:j1", "text": "next"}, state, self.ctx)
            state["liveAccounts"]["a"]["sendStats"]["lastAt"] = 0
            second = boss.execute("send", {"target": "dm:b1:j1", "text": "next"}, state, self.ctx)
            self.assertIs(second["sent"], True)
        self.assertEqual(self.client.send.call_count, 2)
        self.assertEqual(state["liveAccounts"]["a"]["sendStats"]["cooldownMs"], 60000)

    def test_send_daily_quota_is_enforced_and_resets_next_day(self):
        self.ctx.config = {"accounts": {"a": {"safety": {
            "maxDailySends": 1, "minSendIntervalMs": 0, "maxSendIntervalMs": 0}}}}
        state = {}
        self.client.send.return_value = {"messageId": "server-1"}
        with patch.object(boss, "client_for", return_value=self.client):
            first = boss.execute("send", {"target": "dm:b1:j1", "text": "hello"}, state, self.ctx)
            self.assertIs(first["sent"], True)
            with self.assertRaisesRegex(boss.c.HttpError, "每日发送"):
                boss.execute("send", {"target": "dm:b1:j1", "text": "next"}, state, self.ctx)
            state["liveAccounts"]["a"]["sendStats"]["day"] = "2000-01-01"
            second = boss.execute("send", {"target": "dm:b1:j1", "text": "next"}, state, self.ctx)
            self.assertIs(second["sent"], True)
        self.assertEqual(self.client.send.call_count, 2)

    def test_idempotency_replay_is_not_blocked_by_quota(self):
        self.ctx.config = {"accounts": {"a": {"safety": {
            "maxDailySends": 1, "minSendIntervalMs": 60000, "maxSendIntervalMs": 60000}}}}
        state = {}
        self.client.send.return_value = {"messageId": "server-1"}
        args = {"target": "dm:b1:j1", "text": "hello", "idempotencyKey": "same-key"}
        with patch.object(boss, "client_for", return_value=self.client):
            first = boss.execute("send", args, state, self.ctx)
            replay = boss.execute("send", args, state, self.ctx)
        self.assertIs(first["sent"], True)
        self.assertTrue(replay.get("replayed"))
        self.client.send.assert_called_once()

    def test_sensitive_outbound_requires_confirmation(self):
        state = {}
        self.client.send.return_value = {"messageId": "server-1"}
        with patch.object(boss, "client_for", return_value=self.client):
            with self.assertRaisesRegex(boss.c.HttpError, "敏感话题"):
                boss.execute("send", {"target": "dm:b1:j1", "text": "我们可以加微信聊薪资"}, state, self.ctx)
            self.client.send.assert_not_called()
            result = boss.execute("send", {"target": "dm:b1:j1", "text": "我们可以加微信聊薪资",
                                          "confirmSensitive": True}, state, self.ctx)
            self.assertIs(result["sent"], True)
        self.client.send.assert_called_once_with("b1", "j1", "我们可以加微信聊薪资")

    def test_incoming_sensitive_message_and_thread_are_tagged(self):
        state = {}
        self.item["unreadCount"] = 1
        self.item.update({"lastMsgId": "m3", "lastTS": 3})
        self.messages.append({"id": "m3", "sender": "hr", "text": "方便约个面试时间吗", "time": "3"})
        with patch.object(boss, "client_for", return_value=self.client), \
             patch.object(boss.c, "ensure_chat_receive", side_effect=self.receipt) as receive, \
             patch.object(boss.delivery, "archive"):
            boss._poll_live("a", {"poll": {"replayUnread": True}}, state)
        self.assertEqual(receive.call_args.args[3]["sensitiveTopic"]["category"], "interview")
        self.messages = [{"id": "m1", "sender": "hr", "text": "期望薪资多少", "time": "1"}]
        with patch.object(boss, "client_for", return_value=self.client):
            result = boss.execute("thread", {"target": "dm:b1:j1"}, {}, self.ctx)
        self.assertEqual(result["messages"][0]["sensitiveTopic"]["category"], "salary")

    def test_consecutive_poll_failures_back_off_then_pause_until_verify(self):
        self.assertEqual(boss._record_poll_failure("a", TimeoutError("slow"), 60.0), 120.0)
        self.assertEqual(boss._record_poll_failure("a", TimeoutError("slow"), 60.0), 240.0)
        self.assertEqual(boss._record_poll_failure("a", TimeoutError("slow"), 60.0), 60.0)
        state = boss.c.load_state(boss.PDIR, boss.SEED)
        own = state["liveAccounts"]["a"]
        self.assertEqual(own["pollFailures"]["count"], 3)
        self.assertIn("连续 3 次轮询失败", own["blocked"]["reason"])
        with patch.object(boss, "client_for", side_effect=AssertionError("blocked account must not contact Boss")):
            result = boss._poll_live("a", {}, state)
        self.assertTrue(result["paused"])
        self.client.verify.return_value = {"ok": True, "name": "账号"}
        with patch.object(boss, "client_for", return_value=self.client):
            self.assertTrue(boss.execute("verify", {}, state, self.ctx)["ok"])
        self.assertNotIn("blocked", state["liveAccounts"]["a"])
        self.assertNotIn("pollFailures", state["liveAccounts"]["a"])

    def test_listen_uses_exponential_backoff_delay(self):
        delays = []
        def stop(seconds):
            delays.append(seconds)
            raise KeyboardInterrupt
        with patch.object(boss, "_automatic_enabled", return_value=True), \
             patch.object(boss, "_poll_once", side_effect=TimeoutError("slow")), \
             patch.object(boss.signal, "signal"), \
             patch.object(boss.time, "sleep", side_effect=stop):
            with self.assertRaises(KeyboardInterrupt):
                boss.listen("a", {})
        self.assertEqual(delays, [120.0])

    def test_login_and_verify_use_standard_dynamic_channel_contract(self):
        manifest = json.loads((boss.PDIR / "plugin.json").read_text())
        self.assertEqual(manifest["channel"]["login"], "qr")
        self.client.login_start.return_value = {"key": "session", "image": "data:image/png;base64,AA=="}
        self.client.login_poll.return_value = {"status": "done", "name": "账号"}
        self.client.verify.return_value = {"ok": True, "name": "账号"}
        with patch.object(boss, "client_for", return_value=self.client):
            self.assertIn("image", boss.execute("login-start", {}, {}, self.ctx))
            self.assertEqual(boss.execute("login-poll", {"key": "session"}, {}, self.ctx)["status"], "done")
            self.assertTrue(boss.execute("verify", {}, {}, self.ctx)["ok"])


if __name__ == "__main__":
    unittest.main()
