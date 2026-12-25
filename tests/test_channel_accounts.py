"""Channel account credential store, verification, QR login, and viewer API tests."""
from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from multi_freehand.runtime import channels, config as cfg, plugin_registry, plugins, viewer  # noqa: E402
from multi_freehand.runtime.channel_workers import channel_worker_specs
from multi_freehand.runtime.router import Router


class MockServer:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):  # noqa: D401
                return

            def _respond(self):
                length = int(self.headers.get("content-length") or 0)
                raw = self.rfile.read(length) if length else b""
                try:
                    body = json.loads(raw) if raw else None
                except json.JSONDecodeError:
                    body = raw.decode("utf-8", "replace")
                path = self.path.split("?", 1)[0]
                outer.calls.append((self.command, self.path, body, dict(self.headers)))
                handler = outer.routes.get((self.command, path)) or outer.routes.get((self.command, "*"))
                if handler is None:
                    payload = {"error": f"unexpected {self.command} {path}"}
                    status = 404
                else:
                    result = handler(self.path, body, self.headers)
                    status, payload = result if isinstance(result, tuple) else (200, result)
                encoded = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            do_GET = _respond
            do_POST = _respond

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class ChannelStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "home"
        cfg.ensure_layout(self.home)
        plugins.install_bin_shims(self.home)

    def test_saved_empty_config_does_not_restore_default_worker(self):
        channels.add_channel_account(self.home, "qq", "default")
        channels.set_channel_credential(self.home, "qq", "default", {"appId": "app", "appSecret": "secret"})
        self.assertIn("qq-default", channel_worker_specs(self.home))
        plugin_registry.set_plugin_config(self.home, "qq", {})
        self.assertNotIn("qq-default", channel_worker_specs(self.home))
        channel = next(c for c in channels.channel_inventory(self.home) if c["id"] == "qq")
        plugin = next(p for p in plugin_registry.plugin_inventory(self.home) if p["id"] == "qq")
        self.assertEqual(channel["accounts"], [])
        self.assertEqual(plugin["config"], {})

        path = self.home / "states" / "plugins" / "qq" / "config.json"
        path.write_text("{broken", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Invalid JSON"):
            plugin_registry.plugin_inventory(self.home)
        self.assertNotIn("qq-default", channel_worker_specs(self.home))

    def test_inventory_defaults_and_credential_store(self) -> None:
        inventory = channels.channel_inventory(self.home)
        by_id = {item["id"]: item for item in inventory}
        self.assertEqual(set(by_id), {"lark", "qq", "bili", "tieba", "github", "boss", "fanqie"})
        lark = by_id["lark"]
        self.assertEqual(lark["label"], "飞书")
        self.assertEqual(lark["create"]["url"], "https://open.feishu.cn/app")
        self.assertEqual([field["key"] for field in lark["fields"]], ["appId", "appSecret", "verificationToken"])
        for channel_id in ("lark", "qq", "bili", "tieba", "github", "boss", "fanqie"):
            self.assertEqual(by_id[channel_id]["accounts"], [])
        self.assertEqual(by_id["bili"].get("login"), "qr")
        self.assertEqual(by_id["tieba"].get("login"), "qr")
        self.assertEqual(by_id["fanqie"].get("login"), "qr")
        self.assertEqual([field["key"] for field in by_id["fanqie"]["fields"]], ["sessionid"])
        self.assertTrue(by_id["fanqie"]["fields"][0]["secret"])
        self.assertEqual([field["key"] for field in by_id["tieba"]["fields"]], ["bduss"])
        self.assertTrue(by_id["tieba"]["fields"][0]["secret"])
        self.assertNotIn("login", by_id["github"])
        self.assertEqual([field["key"] for field in by_id["github"]["fields"]], ["token"])
        self.assertTrue(by_id["github"]["fields"][0]["secret"])
        self.assertIn("scopes=notifications,repo", by_id["github"]["create"]["url"])
        self.assertEqual(by_id["qq"]["create"]["url"], "https://q.qq.com/")

        self.assertEqual(
            channels.add_channel_account(self.home, "lark", "default"),
            {"plugin": "lark", "account": "default"},
        )
        with self.assertRaisesRegex(ValueError, "App Secret is required"):
            channels.set_channel_credential(self.home, "lark", "default", {"appId": "cli_x"})
        result = channels.set_channel_credential(
            self.home, "lark", "default",
            {"appId": " cli_x ", "appSecret": "sec_x", "verificationToken": "verify_x"},
        )
        self.assertEqual(result, {"plugin": "lark", "account": "default", "configured": True})
        credential_file = self.home / "states" / "plugins" / "lark" / "accounts" / "default.json"
        self.assertEqual(credential_file.stat().st_mode & 0o777, 0o600)
        self.assertEqual(
            json.loads(credential_file.read_text(encoding="utf-8")),
            {"appId": "cli_x", "appSecret": "sec_x", "verificationToken": "verify_x"},
        )
        lark_account = next(item for item in channels.channel_inventory(self.home) if item["id"] == "lark")
        account = lark_account["accounts"][0]
        self.assertTrue(account["configured"])
        self.assertEqual(account["configuredFields"], ["appId", "appSecret", "verificationToken"])
        self.assertEqual(account["values"], {"appId": "cli_x"})
        self.assertNotIn("sec_x", json.dumps(channels.channel_inventory(self.home)))

        # Blank required fields keep stored values; blank optional fields are removed.
        channels.set_channel_credential(
            self.home, "lark", "default",
            {"appId": "", "appSecret": " sec_y ", "verificationToken": ""},
        )
        stored = json.loads(credential_file.read_text(encoding="utf-8"))
        self.assertEqual(stored, {"appId": "cli_x", "appSecret": "sec_y"})
        with self.assertRaisesRegex(ValueError, "must be a string"):
            channels.set_channel_credential(self.home, "lark", "default", {"appId": 12})

    def test_add_account_without_identifier_allocates_next_name(self) -> None:
        self.assertEqual(
            channels.add_channel_account(self.home, "github"),
            {"plugin": "github", "account": "account1"},
        )
        self.assertEqual(
            channels.add_channel_account(self.home, "github"),
            {"plugin": "github", "account": "account2"},
        )
        github = next(item for item in channels.channel_inventory(self.home) if item["id"] == "github")
        self.assertEqual([item["account"] for item in github["accounts"]], ["account1", "account2"])
        channels.delete_channel_account(self.home, "github", "account1")
        self.assertEqual(
            channels.add_channel_account(self.home, "github"),
            {"plugin": "github", "account": "account1"},
        )
        plugin_registry.set_plugin_config(self.home, "qq", {})
        self.assertEqual(
            channels.add_channel_account(self.home, "qq"),
            {"plugin": "qq", "account": "account1"},
        )

    def test_add_and_delete_account_removes_credential(self) -> None:
        self.assertEqual(
            channels.add_channel_account(self.home, "lark", "work", " 工作机器人 "),
            {"plugin": "lark", "account": "work"},
        )
        inventory = channels.channel_inventory(self.home)
        lark = next(item for item in inventory if item["id"] == "lark")
        accounts = {item["account"]: item for item in lark["accounts"]}
        self.assertEqual(accounts["work"]["title"], "工作机器人")
        self.assertFalse(accounts["work"]["configured"])
        with self.assertRaisesRegex(ValueError, "already exists"):
            channels.add_channel_account(self.home, "lark", "work")
        with self.assertRaisesRegex(ValueError, "not a channel plugin"):
            channels.add_channel_account(self.home, "local", "work")
        channels.set_channel_credential(
            self.home, "lark", "work", {"appId": "cli_w", "appSecret": "sec_w"}
        )
        credential_file = self.home / "states" / "plugins" / "lark" / "accounts" / "work.json"
        self.assertTrue(credential_file.exists())
        self.assertEqual(
            channels.delete_channel_account(self.home, "lark", "work"),
            {"plugin": "lark", "account": "work", "removed": True},
        )
        self.assertFalse(credential_file.exists())
        lark = next(item for item in channels.channel_inventory(self.home) if item["id"] == "lark")
        self.assertNotIn("work", [item["account"] for item in lark["accounts"]])
        with self.assertRaisesRegex(ValueError, "Unknown channel account"):
            channels.delete_channel_account(self.home, "lark", "work")

    def test_bili_credential_hint_and_bound_chat(self) -> None:
        channels.add_channel_account(self.home, "bili", "default")
        credential_file = self.home / "states" / "plugins" / "bili" / "accounts" / "default.json"
        credential_file.parent.mkdir(parents=True, exist_ok=True)
        credential_file.write_text(
            json.dumps({"sessdata": "sess", "dedeuserid": "12345"}),
            encoding="utf-8",
        )
        cfg.write_json(
            self.home / "states" / "chat-bili-default" / "record.json",
            {"id": "chat-bili-default", "kind": "chat", "channel": "bili", "account": "default"},
        )
        bili = next(item for item in channels.channel_inventory(self.home) if item["id"] == "bili")
        account = bili["accounts"][0]
        self.assertTrue(account["configured"])
        self.assertEqual(account["hint"], "12345")
        self.assertEqual(account["boundChat"], "chat-bili-default")
        self.assertNotIn("sess", json.dumps(bili))
        self.assertEqual(channels.required_channel_keys({"credentialKeys": ["sessdata", "dedeuserid"]}),
                         ["sessdata", "dedeuserid"])


class ChannelVerifyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "home"
        cfg.ensure_layout(self.home)
        plugins.install_bin_shims(self.home)

    def test_lark_verify_uses_credentials_and_base_url(self) -> None:
        seen = {}

        def token(path, body, headers):
            seen["token_body"] = body
            return {"code": 0, "tenant_access_token": "tenant-token"}

        def info(path, body, headers):
            seen["info_auth"] = headers.get("authorization")
            return {"code": 0, "bot": {"app_name": "测试机器人"}}

        server = MockServer({
            ("POST", "/lark/auth/v3/tenant_access_token/internal"): token,
            ("GET", "/lark/bot/v3/info"): info,
        })
        self.addCleanup(server.close)
        cfg.write_json(
            self.home / "states" / "plugins" / "lark" / "config.json",
            {"accounts": {"default": {"baseURL": f"{server.base}/lark"}}},
        )
        channels.set_channel_credential(
            self.home, "lark", "default", {"appId": "cli_test", "appSecret": "sec_test"}
        )
        cfg.write_json(
            self.home / "states" / "chat-lark-default" / "record.json",
            {
                "id": "chat-lark-default",
                "kind": "chat",
                "channel": "lark",
                "account": "default",
                "title": "飞书:旧名称",
            },
        )
        result = channels.verify_channel_account(self.home, "lark", "default")
        self.assertEqual(
            result,
            {"ok": True, "account": "default", "appId": "cli_test", "botName": "测试机器人"},
        )
        self.assertEqual(seen["token_body"], {"app_id": "cli_test", "app_secret": "sec_test"})
        self.assertEqual(seen["info_auth"], "Bearer tenant-token")
        lark = next(item for item in channels.channel_inventory(self.home) if item["id"] == "lark")
        self.assertEqual(lark["accounts"][0]["title"], "飞书:测试机器人")
        self.assertEqual(
            cfg.read_agent_record(self.home, "chat-lark-default")["title"],
            "飞书:测试机器人",
        )

        (self.home / "states" / "plugins" / "lark" / "accounts" / "default.json").unlink()
        with self.assertRaisesRegex(ValueError, "Lark App ID is required"):
            channels.verify_channel_account(self.home, "lark", "default")

    def test_qq_verify_checks_gateway(self) -> None:
        seen = {}

        def token(path, body, headers):
            seen["token_body"] = body
            return {"access_token": "qq-token"}

        def gateway(path, body, headers):
            seen["gateway_auth"] = headers.get("authorization")
            return {"url": "wss://gateway.invalid"}

        server = MockServer({
            ("POST", "/qq/token"): token,
            ("GET", "/qq/gateway/bot"): gateway,
        })
        self.addCleanup(server.close)
        cfg.write_json(
            self.home / "states" / "plugins" / "qq" / "config.json",
            {"accounts": {"default": {
                "baseURL": f"{server.base}/qq",
                "tokenURL": f"{server.base}/qq/token",
            }}},
        )
        channels.set_channel_credential(
            self.home, "qq", "default", {"appId": "qq-app", "appSecret": "qq-secret"}
        )
        self.assertEqual(
            channels.verify_channel_account(self.home, "qq", "default"),
            {"ok": True, "account": "default", "appId": "qq-app", "gateway": True},
        )
        self.assertEqual(seen["token_body"], {"appId": "qq-app", "clientSecret": "qq-secret"})
        self.assertEqual(seen["gateway_auth"], "QQBot qq-token")

    def test_bili_verify_reports_profile_and_rejects_logged_out(self) -> None:
        status = {"mode": "ok"}

        def nav(path, body, headers):
            if status["mode"] == "ok":
                return {"code": 0, "data": {"isLogin": True, "mid": 123, "uname": "小鱼"}}
            return {"code": -101, "message": "账号未登录"}

        server = MockServer({("GET", "/bili/nav"): nav})
        self.addCleanup(server.close)
        cfg.write_json(
            self.home / "states" / "plugins" / "bili" / "config.json",
            {"accounts": {"default": {"navURL": f"{server.base}/bili/nav"}}},
        )
        channels.set_channel_credential(
            self.home, "bili", "default", {"sessdata": "sess", "dedeuserid": "123"}
        )
        self.assertEqual(
            channels.verify_channel_account(self.home, "bili", "default"),
            {"ok": True, "account": "default", "uid": "123", "uname": "小鱼"},
        )
        bili = next(item for item in channels.channel_inventory(self.home) if item["id"] == "bili")
        self.assertEqual(bili["accounts"][0]["title"], "Bilibili:小鱼")
        status["mode"] = "logged-out"
        with self.assertRaisesRegex(ValueError, "未登录"):
            channels.verify_channel_account(self.home, "bili", "default")

    def test_bili_qr_login_pending_scanned_done_and_expired(self) -> None:
        fake_python = Path(self.tmp.name) / "fake-python"
        fake_python.write_text("#!/bin/sh\nprintf '%s' 'data:image/png;base64,FAKEQR'\n", encoding="utf-8")
        fake_python.chmod(0o755)
        responses = [
            {"code": 0, "data": {"code": 86101}},
            {"code": 0, "data": {"code": 86090}},
            {"code": 0, "data": {
                "code": 0,
                "refresh_token": "refresh-token",
                "url": "https://passport.bilibili.com/x/passport-login/web/crossDomain?DedeUserID=456&SESSDATA=sess%2Cx&bili_jct=csrf-token",
            }},
        ]

        def generate(path, body, headers):
            self.assertIn("qrcode/generate", path)
            return {"code": 0, "data": {
                "url": "https://passport.bilibili.com/h5?qrcode_key=qr-key",
                "qrcode_key": "qr-key",
            }}

        def poll(path, body, headers):
            self.assertIn("qrcode_key=qr-key", path)
            return responses.pop(0)

        server = MockServer({
            ("GET", "/x/passport-login/web/qrcode/generate"): generate,
            ("GET", "/x/passport-login/web/qrcode/poll"): poll,
        })
        self.addCleanup(server.close)
        cfg.write_json(
            self.home / "states" / "plugins" / "bili" / "config.json",
            {"accounts": {"default": {
                "passportURL": server.base,
                "python": str(fake_python),
            }}},
        )
        started = channels.start_channel_login(self.home, "bili", "default")
        self.assertEqual(started["image"], "data:image/png;base64,FAKEQR")
        self.assertTrue(started["session"])
        session = started["session"]
        session_file = self.home / "runtime/channel-logins" / f"{session}.json"
        self.assertEqual(session_file.stat().st_mode & 0o777, 0o600)
        # A stopped ABox instance handles each request in a fresh bridge process.
        code = ("import json,sys; from pathlib import Path; "
                "from multi_freehand.runtime.channels import poll_channel_login; "
                "print(json.dumps(poll_channel_login(Path(sys.argv[1]), sys.argv[2])))")
        result = subprocess.check_output([sys.executable, "-c", code, str(self.home), session],
                                         cwd=REPO, text=True)
        self.assertEqual(json.loads(result), {"status": "pending"})
        self.assertEqual(channels.poll_channel_login(self.home, session), {"status": "scanned"})
        self.assertEqual(
            channels.poll_channel_login(self.home, session),
            {"status": "done", "uid": "456"},
        )
        credential_file = self.home / "states" / "plugins" / "bili" / "accounts" / "default.json"
        self.assertEqual(credential_file.stat().st_mode & 0o777, 0o600)
        stored = json.loads(credential_file.read_text(encoding="utf-8"))
        self.assertEqual(stored["sessdata"], "sess%2Cx")
        self.assertEqual(stored["bili_jct"], "csrf-token")
        self.assertEqual(stored["ac_time_value"], "refresh-token")
        self.assertEqual(stored["dedeuserid"], "456")
        self.assertGreater(stored["saved_at"], 0)
        with self.assertRaisesRegex(ValueError, "Unknown channel login session"):
            channels.poll_channel_login(self.home, session)

        responses.append({"code": 0, "data": {"code": 86038}})
        expired = channels.start_channel_login(self.home, "bili", "default")
        self.assertEqual(channels.poll_channel_login(self.home, expired["session"]), {"status": "expired"})
        with self.assertRaisesRegex(ValueError, "Unknown channel login session"):
            channels.poll_channel_login(self.home, expired["session"])
        with self.assertRaisesRegex(ValueError, "does not support QR login"):
            channels.start_channel_login(self.home, "lark", "default")


class ChannelViewerApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "home"
        cfg.ensure_layout(self.home)
        plugins.install_bin_shims(self.home)
        self.server = viewer.start_viewer(self.home, 0, host="127.0.0.1", router=Router(self.home))
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def request(self, path, method="GET", payload=None):
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {"content-type": "application/json"} if data is not None else {}
        request = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        with urllib.request.urlopen(request, timeout=20) as response:
            raw = response.read().decode("utf-8")
            return json.loads(raw) if raw else {}

    def test_workbench_channels_and_account_routes(self) -> None:
        lark_server = MockServer({
            ("POST", "/lark/auth/v3/tenant_access_token/internal"): lambda p, b, h: {
                "code": 0, "tenant_access_token": "token",
            },
            ("GET", "/lark/bot/v3/info"): lambda p, b, h: {"code": 0, "bot": {"app_name": "机器人"}},
        })
        self.addCleanup(lark_server.close)

        workbench = self.request("/api/workbench")
        plugins_by_id = {item["id"]: item for item in workbench["plugins"]}
        self.assertEqual(plugins_by_id["abox"]["relative"], "backend/abox")
        self.assertEqual(plugins_by_id["lark"]["relative"], "channel/lark")
        self.assertNotIn("memory", plugins_by_id)
        channels_by_id = {item["id"]: item for item in workbench["channels"]}
        self.assertEqual(set(channels_by_id), {"lark", "qq", "bili", "tieba", "github", "boss", "fanqie"})
        for channel_id in ("lark", "qq", "bili", "tieba", "github", "boss", "fanqie"):
            self.assertEqual(channels_by_id[channel_id]["accounts"], [])

        self.request("/api/channels/lark/accounts", "POST", {"account": "work", "title": "工作"})
        verify_path = "/api/channels/lark/accounts/work/verify"
        with self.assertRaises(urllib.error.HTTPError):
            self.request(verify_path, "POST", {})
        self.assertIsNone(cfg.find_chat(self.home, "lark", "work"))
        self.request(
            "/api/plugins/lark/config", "PUT",
            {"config": {"accounts": {
                "default": {},
                "work": {"title": "工作", "baseURL": f"{lark_server.base}/lark"},
            }}},
        )
        self.request(
            "/api/channels/lark/accounts/work/credential", "PUT",
            {"appId": "cli_work", "appSecret": "sec_work", "verificationToken": "verify"},
        )
        credential_file = self.home / "states" / "plugins" / "lark" / "accounts" / "work.json"
        self.assertEqual(credential_file.stat().st_mode & 0o777, 0o600)
        with urllib.request.urlopen(self.base + "/api/workbench", timeout=20) as response:
            raw = response.read().decode("utf-8")
        self.assertNotIn("sec_work", raw)
        lark = next(item for item in json.loads(raw)["channels"] if item["id"] == "lark")
        work = next(item for item in lark["accounts"] if item["account"] == "work")
        self.assertTrue(work["configured"])
        self.assertEqual(work["values"], {"appId": "cli_work"})
        self.assertEqual(work["configuredFields"], ["appId", "appSecret", "verificationToken"])

        self.assertFalse(work.get("boundChat"))
        verified = self.request(verify_path, "POST", {})
        self.assertEqual(verified["botName"], "机器人")
        self.assertEqual(verified["appId"], "cli_work")
        chat = cfg.find_chat(self.home, "lark", "work")["id"]
        self.assertEqual(verified["boundChat"], chat)
        self.assertEqual(self.request(verify_path, "POST", {})["boundChat"], chat)
        self.assertEqual([r["id"] for r in cfg.list_agent_records(self.home)], [chat])

        self.request("/api/channels/lark/accounts/work", "DELETE")
        self.assertFalse(credential_file.exists())
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.request("/api/channels/lark/accounts/work/verify", "POST", {})
        self.assertIn("Unknown channel account", error.exception.read().decode("utf-8"))
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.request("/api/channels/local/accounts", "POST", {"account": "x"})
        self.assertIn("not a channel plugin", error.exception.read().decode("utf-8"))

    def test_add_account_auto_id_and_profile_route(self) -> None:
        server = MockServer({
            ("GET", "/user"): lambda p, b, h: {"login": "octocat", "id": 42, "name": "Octo Cat"},
        })
        self.addCleanup(server.close)
        created = self.request("/api/channels/github/accounts", "POST", {})
        self.assertEqual(created, {"plugin": "github", "account": "account1"})
        self.request(
            "/api/plugins/github/config", "PUT",
            {"config": {"accounts": {
                "account1": {"apiURL": server.base},
            }}},
        )
        self.request(
            "/api/channels/github/accounts/account1/credential", "PUT",
            {"token": "token-123"},
        )
        refreshed = self.request("/api/channels/github/accounts/account1/profile", "POST", {})
        self.assertEqual(
            refreshed,
            {"plugin": "github", "account": "account1", "title": "GitHub:octocat"},
        )
        workbench = self.request("/api/workbench")
        github = next(item for item in workbench["channels"] if item["id"] == "github")
        account = next(item for item in github["accounts"] if item["account"] == "account1")
        self.assertEqual(account["title"], "GitHub:octocat")
        self.assertTrue(account["configured"])
        self.assertEqual(account["hint"], "octocat")

    def test_chat_titles_sync_with_account_title(self) -> None:
        server = MockServer({
            ("GET", "/user"): lambda p, b, h: {"login": "octocat", "id": 42},
        })
        self.addCleanup(server.close)
        self.request("/api/plugins/github/config", "PUT", {"config": {"accounts": {
            "account1": {"apiURL": server.base, "title": "GitHub:旧名称"},
        }}})
        self.request(
            "/api/channels/github/accounts/account1/credential", "PUT", {"token": "token-123"},
        )
        cfg.write_json(
            self.home / "states" / "chat-github-account1" / "record.json",
            {
                "id": "chat-github-account1",
                "kind": "chat",
                "channel": "github",
                "account": "account1",
                "title": "GitHub:旧名称",
            },
        )
        cfg.write_json(
            self.home / "states" / "chat-github-other" / "record.json",
            {
                "id": "chat-github-other",
                "kind": "chat",
                "channel": "github",
                "account": "default",
                "title": "GitHub:default",
            },
        )
        refreshed = self.request("/api/channels/github/accounts/account1/profile", "POST", {})
        self.assertEqual(refreshed["title"], "GitHub:octocat")
        self.assertEqual(
            cfg.read_agent_record(self.home, "chat-github-account1")["title"],
            "GitHub:octocat",
        )
        self.assertEqual(
            cfg.read_agent_record(self.home, "chat-github-other")["title"],
            "GitHub:default",
        )
        plugin_registry.set_plugin_config(
            self.home, "github", {"accounts": {"account1": {"apiURL": server.base, "title": "GitHub:新名称"}}},
        )
        self.assertEqual(
            cfg.read_agent_record(self.home, "chat-github-account1")["title"],
            "GitHub:新名称",
        )

    def test_bili_qr_login_routes(self) -> None:
        fake_python = Path(self.tmp.name) / "fake-python"
        fake_python.write_text("#!/bin/sh\nprintf '%s' 'data:image/png;base64,FAKEQR'\n", encoding="utf-8")
        fake_python.chmod(0o755)
        status = {"value": 86101}

        def generate(path, body, headers):
            return {"code": 0, "data": {"url": "https://example.invalid/qr", "qrcode_key": "key-1"}}

        def poll(path, body, headers):
            if status["value"] == 0:
                return {"code": 0, "data": {
                    "code": 0,
                    "url": "https://example.invalid/done?DedeUserID=777&SESSDATA=sess&bili_jct=jct",
                }}
            return {"code": 0, "data": {"code": status["value"]}}

        passport = MockServer({
            ("GET", "/x/passport-login/web/qrcode/generate"): generate,
            ("GET", "/x/passport-login/web/qrcode/poll"): poll,
        })
        self.addCleanup(passport.close)
        self.request(
            "/api/plugins/bili/config", "PUT",
            {"config": {"accounts": {"default": {
                "passportURL": passport.base,
                "python": str(fake_python),
            }}}},
        )
        started = self.request("/api/channels/bili/accounts/default/login", "POST", {})
        self.assertEqual(started["image"], "data:image/png;base64,FAKEQR")
        session = started["session"]
        self.assertEqual(self.request("/api/channel-logins/" + session)["status"], "pending")
        status["value"] = 0
        self.assertEqual(
            self.request("/api/channel-logins/" + session),
            {"status": "done", "uid": "777"},
        )
        workbench = self.request("/api/workbench")
        bili = next(item for item in workbench["channels"] if item["id"] == "bili")
        self.assertTrue(bili["accounts"][0]["configured"])
        self.assertEqual(bili["accounts"][0]["hint"], "777")
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.request("/api/channel-logins/" + session)
        self.assertIn("Unknown channel login session", error.exception.read().decode("utf-8"))


class RuntimeCredentialReconcileTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "instance"
        self.home = self.root / "home"
        cfg.ensure_layout(self.home)
        plugins.install_bin_shims(self.home)
        self.plugin_dir = self.home / "plugins" / "channel" / "demo"
        self.plugin_dir.mkdir(parents=True)
        (self.plugin_dir / "plugin.json").write_text(json.dumps({
            "kind": "external",
            "description": "demo",
            "storage": "../../_shared/storage.py",
            "cli": ["python3", "worker.py"],
            "channel": {
                "label": "演示",
                "fields": [{"key": "token", "label": "Token", "secret": True}],
            },
        }), encoding="utf-8")
        self.started_log = self.plugin_dir / "started.log"
        (self.plugin_dir / "worker.py").write_text(
            "import time\n"
            "from pathlib import Path\n"
            "with Path(__file__).with_name('started.log').open('a') as handle:\n"
            "    handle.write('start\\n')\n"
            "time.sleep(60)\n",
            encoding="utf-8",
        )
        cfg.write_json(
            self.home / "states" / "plugins" / "demo" / "config.json",
            {"accounts": {"default": {"title": "演示"}}},
        )
        self.core_port = self._free_port()
        env = {
            **os.environ,
            "PYTHONPATH": str(REPO),
        }
        self.runtime = subprocess.Popen(
            [sys.executable, "-m", "multi_freehand", "--home", str(self.home), "serve", "--port", str(self.core_port)],
            cwd=str(REPO),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        self.addCleanup(self._cleanup)

    @staticmethod
    def _free_port() -> int:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            return sock.getsockname()[1]

    def _cleanup(self) -> None:
        if self.runtime.poll() is None:
            try:
                os.killpg(self.runtime.pid, signal.SIGTERM)
            except OSError:
                pass
            try:
                self.runtime.wait(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(self.runtime.pid, signal.SIGKILL)
                except OSError:
                    pass
                try:
                    self.runtime.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    pass
        for entry in self._channels().values():
            pid = entry.get("pid") if isinstance(entry, dict) else None
            if isinstance(pid, int) and self._alive(pid):
                try:
                    os.killpg(pid, signal.SIGKILL)
                except OSError:
                    pass

    @staticmethod
    def _alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False

    def _channels(self) -> dict:
        try:
            data = json.loads((self.home / "runtime" / "channels.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _wait(self, predicate, message: str, timeout: float = 10.0) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if predicate():
                return
            time.sleep(0.05)
        self.fail(message)

    def _started_count(self) -> int:
        try:
            return len(self.started_log.read_text(encoding="utf-8").splitlines())
        except OSError:
            return 0

    def test_channel_worker_requires_credential_and_restarts_on_change(self) -> None:
        self._wait(
            lambda: self._health_ok(),
            "runtime did not start",
        )
        self.assertNotIn("demo-default", self._channels())
        self.assertEqual(self._started_count(), 0)

        channels.write_channel_credential(self.home, "demo", "default", {"token": "one"})
        self._wait(
            lambda: "demo-default" in self._channels() and self._started_count() == 1,
            "worker did not start after credential was stored",
        )
        first = self._channels()["demo-default"]["pid"]
        self.assertTrue(self._alive(first))

        channels.write_channel_credential(self.home, "demo", "default", {"token": "two"})
        self._wait(
            lambda: "demo-default" in self._channels()
            and self._channels()["demo-default"]["pid"] != first
            and self._started_count() == 2,
            "worker did not restart after credential changed",
        )
        second = self._channels()["demo-default"]["pid"]
        self.assertNotEqual(first, second)
        self._wait(lambda: not self._alive(first), "old worker survived credential change")
        self.assertTrue(self._alive(second))

        (self.home / "states" / "plugins" / "demo" / "accounts" / "default.json").unlink()
        self._wait(
            lambda: "demo-default" not in self._channels() and not self._alive(second),
            "worker did not stop after credential was removed",
        )

    def _health_ok(self) -> bool:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{self.core_port}/health", timeout=0.5) as response:
                data = json.loads(response.read().decode("utf-8") or "{}")
        except Exception:  # noqa: BLE001
            return False
        return data.get("pid") == self.runtime.pid


if __name__ == "__main__":
    unittest.main()
