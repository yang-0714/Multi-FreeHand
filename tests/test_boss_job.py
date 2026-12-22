import importlib.util
import json
import os
import stat
import subprocess
import sys
import time
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "plugins/external/boss/cli.py"
spec = importlib.util.spec_from_file_location("boss_job_cli", CLI)
boss = importlib.util.module_from_spec(spec)
assert spec.loader is not None
spec.loader.exec_module(boss)


class BossJobSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.agent = {"id": "chat-boss", "kind": "chat", "channel": "boss", "account": "default"}
        self.ctx = SimpleNamespace(agent=self.agent, agent_id="chat-boss", agent_kind="chat", config={})
        self.snapshot = {"source": "user export path that must not leak", "file": "/secret/export.json", "items": [
            {"index": 0, "bossId": "boss-1", "jobId": "job-1", "bossName": "HR", "bossTitle": "招聘", "company": "公司", "lastMsg": "你好", "lastTime": "now", "unreadCount": 2, "triage": {"needsHuman": False}},
            {"index": 1, "bossId": "", "jobId": "job-2", "lastMsg": "unstable"},
            {"index": 2, "bossId": "boss-2", "jobId": "job-2", "lastMsg": "第二条"},
        ]}

    def tearDown(self):
        self.tmp.cleanup()

    def test_preview_is_bounded_and_hides_platform_ids_and_paths(self):
        result = boss.execute("preview", {"snapshot": self.snapshot}, {}, self.ctx)
        text = json.dumps(result, ensure_ascii=False)
        self.assertEqual(result["count"], 2)
        self.assertEqual(result["skippedWithoutStableConversation"], 1)
        self.assertNotIn("boss-1", text)
        self.assertNotIn("job-1", text)
        self.assertNotIn("/secret/export.json", text)
        self.assertRegex(result["items"][0]["selectionKey"], r"^[0-9a-f]{32}$")
        self.assertTrue(result["readOnly"])
        self.assertFalse(result["outboundSupported"])

    def test_untrusted_triage_is_reduced_and_strict_keys_are_not_truncated(self):
        secret = {"needsHuman": True, "category": {"credential": "TOKEN"},
                  "reason": "safe", "nested": {"path": "/private/resume.md"}}
        long = "x" * (boss.MAX_KEY + 1)
        snapshot = {"items": [
            {"bossId": "boss-1", "jobId": "job-1", "triage": secret, "unreadCount": float("nan")},
            {"bossId": long, "jobId": "job-2", "lastMsg": "must be skipped"},
            {"bossId": "boss-1", "jobId": "job-1" + "x" * 1, "lastMsg": "distinct upstream key"},
        ]}
        result = boss.execute("preview", {"snapshot": snapshot}, {}, self.ctx)
        text = json.dumps(result, ensure_ascii=False)
        self.assertEqual(result["count"], 2)
        self.assertNotIn("TOKEN", text)
        self.assertNotIn("/private/resume.md", text)
        self.assertEqual(result["items"][0]["triage"], {"needsHuman": True, "reason": "safe"})
        self.assertEqual(result["items"][0]["unreadCount"], 0)
        self.assertNotIn("must be skipped", text)
        self.assertNotEqual(boss._event_id("default", ("boss-1", "job-1"), snapshot["items"][0]),
                            boss._event_id("default", ("boss-1", "job-1"), {**snapshot["items"][0], "triage": {"needsHuman": False}}))

    def test_router_unknown_receipt_is_not_success_or_auto_retried(self):
        preview = boss.execute("preview", {"snapshot": self.snapshot}, {}, self.ctx)
        state = {}
        args = {"snapshot": self.snapshot, "select": {"selectionKey": preview["items"][0]["selectionKey"]}}
        for receipt in ({}, {"delivered": "agent"}, {"ok": True, "id": "not-proof"},
                        {"delivered": "channel", "queued": True, "accepted": True, "id": "outbound"},
                        {"delivered": "agent", "id": "wrong-chat", "agent": "a", "chat": "b"},
                        {"delivered": "agent", "id": "wrong-source", "agent": "a", "chat": "a", "source": "channel:other"}):
            with self.subTest(receipt=receipt), patch.object(boss.c, "ensure_chat_receive", return_value=receipt) as receive:
                state = {}
                result = boss.execute("import", args, state, self.ctx)
                self.assertFalse(result["imported"])
                self.assertFalse(result["queued"])
                self.assertEqual(result["outcome"], "unknown")
                self.assertNotIn("routerReceipt", result)
                self.assertEqual(receive.call_count, 1)
                self.assertEqual(state.get("imports", []), [])
        state = {}
        with patch.object(boss.c, "ensure_chat_receive", side_effect=TimeoutError) as receive:
            self.assertEqual(boss.execute("import", args, state, self.ctx)["outcome"], "unknown")
            self.assertEqual(receive.call_count, 1)
            self.assertEqual(state.get("imports", []), [])

    def test_index_only_or_missing_stable_identity_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "stable conversation"):
            boss.execute("import", {"snapshot": self.snapshot, "select": {"index": 0}}, {}, self.ctx)
        with self.assertRaisesRegex(ValueError, "missing or ambiguous"):
            boss.execute("import", {"snapshot": self.snapshot, "select": {"selectionKey": "0" * 32}}, {}, self.ctx)

    def test_import_queues_minimal_inbound_and_duplicate_is_not_requeued(self):
        preview = boss.execute("preview", {"snapshot": self.snapshot}, {}, self.ctx)
        key = preview["items"][0]["selectionKey"]
        calls = []
        def receive(*args, **kwargs):
            calls.append((args, kwargs))
            return {"delivered": "agent", "id": "job-fixture", "agent": "chat-boss",
                    "chat": "chat-boss", "source": f"channel:{args[0]}:{args[1]}:{args[2]}"}
        state = {}
        with patch.object(boss.c, "ensure_chat_receive", side_effect=receive):
            first = boss.execute("import", {"snapshot": self.snapshot, "select": {"selectionKey": key}}, state, self.ctx)
            second = boss.execute("import", {"snapshot": self.snapshot, "select": {"selectionKey": key}}, state, self.ctx)
        self.assertTrue(first["imported"])
        self.assertTrue(second["duplicate"])
        self.assertEqual(len(calls), 1)
        args, kwargs = calls[0]
        self.assertEqual(args[:3], ("boss", "default", "snapshot-" + boss.hashlib.sha256("default\x00boss-1\x00job-1".encode()).hexdigest()[:24]))
        body = args[3]
        text = json.dumps(body, ensure_ascii=False)
        self.assertIn("用户导入的 Boss 直聘会话快照", text)
        self.assertEqual(body["attachment"]["source"], "user-provided dsh-boss-job snapshot")
        self.assertNotIn("boss-1", text)
        self.assertNotIn("job-1", text)
        self.assertNotIn("/secret/export.json", text)
        self.assertFalse(body["attachment"]["outboundSupported"])
        self.assertEqual(kwargs["delivery"], "queue")

    def test_outbound_send_requires_stable_target(self):
        with self.assertRaisesRegex(ValueError, "target"):
            boss.execute("send", {"text": "must not leave the adapter"}, {}, self.ctx)

    def test_manifest_is_dynamic_external_qr_channel(self):
        manifest = json.loads((ROOT / "plugins/external/boss/plugin.json").read_text())
        self.assertEqual(manifest["kind"], "external")
        self.assertNotIn("worker", manifest)
        self.assertEqual(manifest["channel"]["login"], "qr")
        self.assertIn("outboundSupported", CLI.read_text())


if __name__ == "__main__":
    unittest.main()

class BossJobRouterImportTests(unittest.TestCase):
    def setUp(self):
        from multi_freehand.runtime import config as cfg, plugins
        from multi_freehand.runtime.router import Router
        from tests.test_multi_freehand import factory, push_script, text_step
        self.factory, self.push_script, self.text_step = factory, push_script, text_step
        self.cfg, self.plugins = cfg, plugins
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "home"
        cfg.ensure_layout(self.home)
        plugins.install_bundled(self.home)
        self.router = Router(self.home, url="http://127.0.0.1:0", agent_factory=self.factory)
        self.chat = self.router.create_chat("boss", "default", title="Imported snapshots")
        from multi_freehand.runtime.control import control_server
        import threading
        self.control = control_server(self.router, "127.0.0.1", 0, "test")
        self.thread = threading.Thread(target=self.control.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.control.server_address[1]}"

    def tearDown(self):
        self.control.shutdown()
        self.control.server_close()
        self.router.close()
        self.tmp.cleanup()

    def run_cli(self, op, args):
        import subprocess, sys
        env = {**os.environ, "MULTI_FREEHAND_HOME": str(self.home),
               "MULTI_FREEHAND_URL": self.url, "MULTI_FREEHAND_AGENT": "agent:" + self.chat["id"]}
        extra = [] if op == "_account" else ["-"]
        return subprocess.run(
            [sys.executable, str(CLI), op, *extra], input=json.dumps(args, ensure_ascii=False),
            cwd=str(CLI.parent), env=env, capture_output=True, text=True, timeout=8, check=True,
        )

    def test_account_hook_returns_the_local_display_profile(self):
        profile = json.loads(self.run_cli("_account", {"account": "test-label"}).stdout)
        self.assertEqual(profile, {"name": "test-label", "title": "Boss直聘:test-label"})

    def test_plugin_risk_control_skill_is_shared_at_instance_start(self):
        shared = self.home / "agents" / "shared" / "boss" / "boss-risk-control" / "SKILL.md"
        self.assertTrue(shared.is_file())
        text = shared.read_text(encoding="utf-8")
        self.assertIn("name: boss-risk-control", text)
        self.assertIn("code=36", text)
        self.assertFalse((self.cfg.skill_dir(self.home, self.chat["id"]) / "boss-risk-control").exists())
        shared.write_text("stale", encoding="utf-8")
        from multi_freehand.runtime import plugin_registry
        self.plugins.init_plugin(self.home, plugin_registry.get_plugin(self.home, "boss"))
        self.assertIn("name: boss-risk-control", shared.read_text(encoding="utf-8"))

    def test_plugin_init_removes_stale_shared_skill_files(self):
        shared = self.home / "agents" / "shared" / "boss"
        stale = shared / "old-skill" / "SKILL.md"
        stale.parent.mkdir(parents=True, exist_ok=True)
        stale.write_text("old", encoding="utf-8")
        current = shared / "boss-risk-control" / "SKILL.md"
        current.write_text("custom", encoding="utf-8")
        with tempfile.TemporaryDirectory() as tmp:
            plugin_dir = Path(tmp) / "boss"
            (plugin_dir / "skills" / "boss-risk-control").mkdir(parents=True)
            (plugin_dir / "skills" / "boss-risk-control" / "SKILL.md").write_text("source", encoding="utf-8")
            subprocess.run(
                [sys.executable, str(boss.PDIR / "plugin_init.py")],
                input=json.dumps({"plugin": "boss", "pluginDir": str(plugin_dir)}),
                env={**os.environ, "MULTI_FREEHAND_HOME": str(self.home)},
                capture_output=True, text=True, check=True,
            )
            self.assertTrue((plugin_dir / "state").is_dir())
        self.assertFalse(stale.exists())
        self.assertFalse(stale.parent.exists())
        self.assertTrue(current.exists())
        self.assertEqual(current.read_text(encoding="utf-8"), "custom")

    def test_live_message_is_archived_and_delivered_to_real_bound_chat(self):
        messages = [{"id": "old", "sender": "hr", "text": "旧消息"}]
        item = {"bossId": "hr-1", "jobId": "job-1", "unreadCount": 1, "lastMsgId": "old", "lastTS": 1}
        client = SimpleNamespace(
            inbox=lambda page: {"items": [item], "hasMore": False},
            thread=lambda *pair: {"messages": list(messages)},
        )
        self.push_script(self.chat["id"], self.text_step("live inbound consumed"))
        with patch.dict(os.environ, {"MULTI_FREEHAND_HOME": str(self.home), "MULTI_FREEHAND_URL": self.url}), \
             patch.object(boss, "client_for", return_value=client), boss.c.state_lock(boss.PDIR):
            state = {}
            self.assertTrue(boss._poll_live("default", {}, state)["baseline"])
            messages.append({"id": "new", "sender": "hr", "text": "真实渠道入站 fixture"})
            item.update({"lastMsgId": "new", "lastTS": 2})
            self.assertEqual(boss._poll_live("default", {}, state)["received"], 1)
            self.assertEqual(boss._poll_live("default", {}, state)["received"], 0)
        self.router.worker_for(self.chat["id"]).wait_idle(8)
        archive = self.home / "states" / self.chat["id"] / "boss" / "messages.jsonl"
        rows = [json.loads(line) for line in archive.read_text().splitlines()]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["raw"]["text"], "真实渠道入站 fixture")
        self.assertEqual(rows[0]["peer"], "dm:hr-1:job-1")

    def test_router_import_queues_one_user_snapshot_and_duplicate_is_not_requeued(self):
        snapshot = {"items": [{"bossId": "boss-stable", "jobId": "job-stable", "bossName": "HR", "lastMsg": "请看看职位"}]}
        preview = json.loads(self.run_cli("preview", {"snapshot": snapshot}).stdout)
        key = preview["items"][0]["selectionKey"]
        self.push_script(self.chat["id"], self.text_step("import consumed"))
        first = json.loads(self.run_cli("import", {"snapshot": snapshot, "select": {"selectionKey": key}}).stdout)
        self.router.worker_for(self.chat["id"]).wait_idle(8)
        second = json.loads(self.run_cli("import", {"snapshot": snapshot, "select": {"selectionKey": key}}).stdout)
        self.assertTrue(first["imported"], first)
        self.assertEqual(first["delivery"]["chat"], self.chat["id"])
        self.assertTrue(second["duplicate"], second)
        session_files = list((self.home / "states" / self.chat["id"] / "session").rglob("*.json"))
        session_text = "\n".join(path.read_text(encoding="utf-8") for path in session_files)
        self.assertIn("用户导入的 Boss 直聘会话快照", session_text)
        self.assertIn("请看看职位", session_text)
        self.assertNotIn("boss-stable", session_text)
        self.assertNotIn("job-stable", session_text)
        self.assertEqual(self.router.pending_agent_count(self.chat["id"]), 0)
        self.assertFalse(json.loads((ROOT / "plugins/external/boss/plugin.json").read_text()).get("worker"))


    def test_standard_worker_syncs_controlled_provider_into_real_router(self):
        from multi_freehand.runtime import channels, plugin_settings
        provider = self.home / "provider.py"
        snapshot = self.home / "provider.json"
        calls = self.home / "calls"
        provider.write_text("""#!/usr/bin/env python3
from pathlib import Path
p = Path(%r)
p.write_text(str(int(p.read_text() or '0') + 1) if p.exists() else '1')
print(Path(%r).read_text())
""" % (str(calls), str(snapshot)), encoding="utf-8")
        provider.chmod(provider.stat().st_mode | stat.S_IXUSR)
        snapshot.write_text(json.dumps({"items": [{"bossId": "b-worker", "jobId": "j-worker", "lastMsg": "第一条"}]}), encoding="utf-8")
        plugin_settings.write(self.home, "boss", {"accounts": {"default": {
            "providerCommand": [sys.executable, str(provider)],
            "poll": {"enabled": True, "intervalMs": 500},
        }}})
        channels.write_channel_credential(self.home, "boss", "default", {"provider": "local-json-v1"})
        self.push_script(self.chat["id"], self.text_step("automatic sync consumed"))
        env = {**os.environ, "MULTI_FREEHAND_HOME": str(self.home),
               "MULTI_FREEHAND_URL": self.url, "PYTHONPATH": str(ROOT)}
        proc = subprocess.Popen(
            [sys.executable, str(CLI), "worker", json.dumps({"account": "default"})],
            cwd=str(CLI.parent), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            deadline = time.time() + 8
            while time.time() < deadline and (not calls.exists() or calls.read_text().strip() == "0"):
                time.sleep(0.05)
            self.assertTrue(calls.exists(), "worker never ran the configured provider")
            snapshot.write_text(json.dumps({"items": [{"bossId": "b-worker", "jobId": "j-worker", "lastMsg": "第二条"}]}), encoding="utf-8")
            deadline = time.time() + 12
            text = ""
            while time.time() < deadline:
                files = list((self.home / "states" / self.chat["id"] / "session").rglob("*.json"))
                text = "\n".join(f.read_text(encoding="utf-8") for f in files)
                if "第二条" in text:
                    break
                time.sleep(0.1)
            self.assertIn("第二条", text)
            self.assertIn("本地来源观察到的 Boss 直聘会话变化", text)
            self.assertIn("configured local provider observation", text)
            self.assertNotIn("用户导入的 Boss 直聘会话快照", text)
            self.assertNotIn("b-worker", text)
            self.assertNotIn("j-worker", text)
        finally:
            proc.terminate()
            try:
                stdout, stderr = proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                stdout, stderr = proc.communicate(timeout=3)
            if "第二条" not in locals().get("text", ""):
                self.fail(f"worker output={stdout!r} stderr={stderr!r}")


class BossJobProviderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.snapshot_file = self.home / "provider.json"
        self.provider = self.home / "provider.py"
        self.provider.write_text("""#!/usr/bin/env python3
import json
from pathlib import Path
print(Path(%r).read_text())
""" % str(self.snapshot_file), encoding="utf-8")
        self.provider.chmod(self.provider.stat().st_mode | stat.S_IXUSR)
        self.ctx = SimpleNamespace(agent={"id": "chat-boss", "kind": "chat", "channel": "boss", "account": "default"}, config={})
        self.config = {"providerCommand": [sys.executable, str(self.provider)]}
        self.snapshot_file.write_text(json.dumps({"items": [{"bossId": "b1", "jobId": "j1", "lastMsg": "first"}]}), encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def _receipt(self, channel, account, peer, message, *, delivery):
        return {"delivered": "agent", "id": "delivery-1", "agent": "chat-boss", "chat": "chat-boss", "source": f"channel:{channel}:{account}:{peer}"}

    def test_sync_uses_explicit_provider_baseline_then_imports_change(self):
        state = {}
        with patch.object(boss.c, "read_channel_credential", return_value={"provider": "local-json-v1"}), \
             patch.object(boss.c, "ensure_chat_receive", side_effect=self._receipt) as receive:
            baseline = boss._sync_once("default", self.config, state)
            self.assertTrue(baseline["baseline"])
            self.assertEqual(baseline["imported"], 0)
            self.snapshot_file.write_text(json.dumps({"items": [{"bossId": "b1", "jobId": "j1", "lastMsg": "changed"}]}), encoding="utf-8")
            changed = boss._sync_once("default", self.config, state)
            self.snapshot_file.write_text(json.dumps({"items": [{"bossId": "b1", "jobId": "j1", "lastMsg": "changed", "unreadCount": 99, "triage": {"needsHuman": True}}]}), encoding="utf-8")
            bookkeeping = boss._sync_once("default", self.config, state)
            self.snapshot_file.write_text(json.dumps({"items": [{"bossId": "b1", "jobId": "j1", "lastMsg": "new message"}]}), encoding="utf-8")
            newer = boss._sync_once("default", self.config, state)
        self.assertEqual(changed["imported"], 1)
        self.assertEqual(bookkeeping["imported"], 0)
        self.assertEqual(newer["imported"], 1)
        self.assertEqual(receive.call_count, 2)
        body = receive.call_args.args[3]
        self.assertEqual(body["attachment"]["lastMsg"], "new message")
        self.assertEqual(body["attachment"]["source"], "configured local provider observation")
        self.assertNotIn("b1", json.dumps(body, ensure_ascii=False))

    def test_two_accounts_have_independent_baselines(self):
        state = {}
        with patch.object(boss.c, "read_channel_credential", return_value={"provider": "local-json-v1"}):
            first = boss._sync_once("one", self.config, state)
            second = boss._sync_once("two", self.config, state)
        self.assertTrue(first["baseline"])
        self.assertTrue(second["baseline"])
        self.assertEqual(set(state["syncAccounts"]), {"one", "two"})

    def test_provider_pipes_do_not_require_posix_select(self):
        with patch.object(boss.c, "read_channel_credential", return_value={"provider": "local-json-v1"}), \
             patch("select.select", side_effect=OSError("Windows only supports sockets")):
            result = boss._provider_snapshot("default", self.config)
        self.assertEqual(result["items"][0]["lastMsg"], "first")

    def test_provider_output_limit_is_enforced(self):
        self.provider.write_text("print('x' * 1000)\n", encoding="utf-8")
        with patch.object(boss.c, "read_channel_credential", return_value={"provider": "local-json-v1"}), \
             patch.object(boss, "MAX_PROVIDER_OUTPUT", 128):
            with self.assertRaisesRegex(RuntimeError, "too large"):
                boss._provider_snapshot("default", self.config)

    def test_provider_requires_explicit_source_and_rejects_dsh(self):
        with patch.object(boss.c, "read_channel_credential", return_value={}):
            with self.assertRaisesRegex(ValueError, "explicitly authorize"):
                boss._provider_command("default", self.config)
        with patch.object(boss.c, "read_channel_credential", return_value={"provider": "local-json-v1"}):
            with self.assertRaisesRegex(ValueError, "direct dsh"):
                boss._provider_command("default", {"providerCommand": ["/usr/bin/dsh-boss-job"]})

    def test_worker_specs_need_real_nonsecret_provider_field(self):
        from multi_freehand.runtime import channels, config as cfg, plugin_settings, plugins
        from multi_freehand.runtime.channel_workers import channel_worker_specs
        cfg.ensure_layout(self.home)
        plugins.install_bundled(self.home)
        plugin_settings.write(self.home, "boss", {"accounts": {"demo": {"providerCommand": [str(self.provider)]}}})
        self.assertNotIn("boss-demo", channel_worker_specs(self.home))
        channels.write_channel_credential(self.home, "boss", "demo", {"provider": "local-json-v1"})
        specs = channel_worker_specs(self.home)
        self.assertIn("boss-demo", specs)
        self.assertEqual(specs["boss-demo"]["plugin_id"], "boss")
        with patch.object(boss.c, "load_state", return_value={}):
            self.assertFalse(boss._automatic_enabled("demo", {"providerCommand": [str(self.provider)]}))

    def test_worker_hard_failure_is_persistently_disabled(self):
        with patch.dict(os.environ, {"MULTI_FREEHAND_HOME": str(self.home)}):
            boss._disable_automatic("default", "provider failed")
            state = boss.c.load_state(boss.PDIR, boss.SEED)
            self.assertEqual(state["syncDisabledAccounts"]["default"]["reason"], "provider failed")
            self.assertFalse(boss._automatic_enabled("default", {**self.config, "poll": {"enabled": True}}))

    def test_worker_pauses_only_uncertain_account_before_next_source_read(self):
        config = {**self.config, "poll": {"enabled": True}}
        baseline = {"items": [
            {"bossId": "synthetic-b1", "jobId": "synthetic-j1", "lastMsg": "old one"},
            {"bossId": "synthetic-b2", "jobId": "synthetic-j2", "lastMsg": "old two"},
        ]}
        changed = {"items": [{**row, "lastMsg": "updated " + str(i)} for i, row in enumerate(baseline["items"])]}
        state = {}
        with patch.object(boss, "_provider_snapshot", return_value=baseline):
            for account in ("test-a", "test-b"):
                self.assertTrue(boss._sync_once(account, config, state)["baseline"])
        with patch.dict(os.environ, {"MULTI_FREEHAND_HOME": str(self.home)}), \
             patch.object(boss, "_provider_snapshot", return_value=changed) as provider, \
             patch.object(boss.c, "ensure_chat_receive", return_value={}) as receive, \
             patch.object(boss.signal, "signal"), \
             patch.object(boss.time, "sleep", side_effect=AssertionError("paused worker must not keep polling")) as sleeper:
            boss.c.write_json(boss.c.state_path(boss.PDIR), state)
            self.assertTrue(boss._automatic_enabled("test-a", config))
            boss.listen("test-a", config)
            receive.assert_called_once()
            provider.assert_called_once_with("test-a", config)
            sleeper.assert_not_called()
            reloaded = boss.c.load_state(boss.PDIR, boss.SEED)
            self.assertEqual(set(reloaded["syncDisabledAccounts"]), {"test-a"})
            self.assertEqual(reloaded["syncAccounts"]["test-a"]["syncSeen"][-1]["outcome"], "unknown")
            self.assertFalse(boss._automatic_enabled("test-a", config))
            self.assertTrue(boss._automatic_enabled("test-b", config))
            boss.listen("test-a", config)
            self.assertTrue(boss._sync_once("test-a", config, reloaded, baseline=False)["paused"])
            provider.assert_called_once_with("test-a", config)
            receive.side_effect = self._receipt
            self.assertEqual(boss._sync_once("test-b", config, reloaded)["imported"], 2)
            self.assertEqual(receive.call_count, 3)

    def test_confirmed_manual_import_does_not_pause_polling_as_unknown(self):
        old = {"bossId": "synthetic-b1", "jobId": "synthetic-j1", "lastMsg": "old"}
        changed = {**old, "lastMsg": "updated"}
        state = {}
        with patch.object(boss, "_provider_snapshot", side_effect=[{"items": [old]}, {"items": [changed]}]), \
             patch.object(boss.c, "ensure_chat_receive", side_effect=self._receipt) as receive:
            self.assertTrue(boss._sync_once("test-a", self.config, state)["baseline"])
            key = boss._selection_key((changed["bossId"], changed["jobId"]))
            self.assertEqual(boss._import({"items": [changed]}, {"selectionKey": key}, "test-a", state)["outcome"], "confirmed")
            result = boss._sync_once("test-a", self.config, state)
            self.assertEqual((result["imported"], result["unknown"], result["skipped"]), (0, 0, 1))
            self.assertFalse(boss._sync_paused(state, "test-a"))
            receive.assert_called_once()

    def test_unknown_provider_result_does_not_change_state(self):
        state = {}
        self.provider.write_text("#!/usr/bin/env python3\nimport time; time.sleep(1)\n", encoding="utf-8")
        with patch.object(boss.c, "read_channel_credential", return_value={"provider": "local-json-v1"}):
            with self.assertRaisesRegex(RuntimeError, "timed out"):
                boss._sync_once("default", {**self.config, "providerTimeoutMs": 100}, state, baseline=False)
        self.assertNotIn("syncInitialized", state)
