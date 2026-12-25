"""Offline Tieba channel tests: parsers, tieba HTTP mock integration, QR login, polling, delivery."""

from __future__ import annotations

import base64
import contextlib
import importlib.util
import io
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch


def delivery_md(rules):
    lines = ["| peer | sender | mode |", "| --- | --- | --- |"]
    for peer, entries in rules.items():
        for sender, mode in entries.items():
            lines.append(f"| {peer} | {sender} | {mode} |")
    return "\n".join(lines) + "\n"

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
if str(REPO / "plugins") not in sys.path:
    sys.path.insert(0, str(REPO / "plugins"))

from _shared import common  # noqa: E402
from multi_freehand.runtime import channels, config as cfg, plugins  # noqa: E402
from multi_freehand.runtime.router import Router  # noqa: E402

spec = importlib.util.spec_from_file_location("tieba_cli_tested", REPO / "plugins/channel/tieba/runtime.py")
tieba = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tieba)
tc = tieba.tc
tim = tieba.tim


class RawServer:
    """Small HTTP server returning JSON, raw bytes, or (status, headers, body)."""

    def __init__(self) -> None:
        self.routes: dict[tuple[str, str], object] = {}
        self.calls: list[dict[str, object]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):  # noqa: D401
                return

            def _handle(self):
                length = int(self.headers.get("content-length") or 0)
                body = self.rfile.read(length) if length else b""
                parsed = urllib.parse.urlsplit(self.path)
                outer.calls.append(
                    {
                        "method": self.command,
                        "path": parsed.path,
                        "query": parsed.query,
                        "body": body,
                        "headers": dict(self.headers),
                    }
                )
                route = outer.routes.get((self.command, parsed.path))
                if route is None:
                    result = (404, {}, b"not found")
                elif callable(route):
                    result = route(parsed.query, body, self.headers)
                else:
                    result = route
                status, headers, payload = outer.normalize(result)
                self.send_response(status)
                self.send_header("Content-Length", str(len(payload)))
                for key, value in headers.items():
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(payload)

            do_GET = _handle
            do_POST = _handle

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @staticmethod
    def normalize(result):
        if isinstance(result, tuple):
            status, headers, body = result
        else:
            status, headers, body = 200, {}, result
        if isinstance(body, (dict, list)):
            payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers = {"Content-Type": "application/json", **headers}
        elif isinstance(body, str):
            payload = body.encode("utf-8")
            headers = {"Content-Type": "text/html; charset=utf-8", **headers}
        else:
            payload = bytes(body)
        return status, headers, payload

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def calls_for(self, path: str) -> list[dict[str, object]]:
        return [call for call in self.calls if call["path"] == path]


class TiebaParserTests(unittest.TestCase):
    def test_parse_list_and_thread(self) -> None:
        listing = (
            "<html><title>测试吧_百度贴吧</title><body>"
            '<a href="/f?kw=x&fid=999">吧</a>'
            '<a href="/p/123?see_lz=1"> 标题一 </a><span class="ti_num">12</span>'
            '<a href="/p/456">标题二</a><span class="ti_num">3</span>'
            '<a href="/p/123?x=1">重复</a></body></html>'
        )
        parsed = tc.parse_list(listing)
        self.assertEqual(parsed["kw"], "测试吧")
        self.assertEqual(parsed["fid"], "999")
        self.assertEqual(
            parsed["threads"],
            [
                {"id": "123", "title": "标题一", "reply": "12"},
                {"id": "456", "title": "标题二", "reply": "3"},
            ],
        )

        thread = (
            "<html><title>第2/3页,回贴列表-测试帖子</title><body>"
            '"offset":0,"current_page":1,"total_page":2,"reply_num":12,"fname":"测试吧",'
            '<a href="/p/123?fid=999">fid</a>'
            '<div class="floor" data-tid="111"><span>{"floor_num":1}</span>'
            '<div class="d_content">第一层<br>内容<img src="https://img.example/a.jpg"></div>'
            '<div class="fr_list" data-list-count="3"></div></div>'
            '<div class="floor" data-tid="222"><span>{"floor_num":2}</span>'
            '<div class="d_content">第二层<img data-url="//img.example/b.jpg?src=https%3A%2F%2Fimg.example%2Freal.jpg"></div>'
            "</div></body></html>"
        )
        parsed = tc.parse_thread(thread)
        self.assertEqual(parsed["title"], "测试帖子")
        self.assertEqual(parsed["kw"], "测试吧")
        self.assertEqual(parsed["fid"], "999")
        self.assertEqual(parsed["page"], 1)
        self.assertEqual(parsed["pages"], 2)
        self.assertEqual(parsed["replyNum"], 12)
        self.assertEqual(parsed["floors"], ["第一层 内容", "第二层"])
        self.assertEqual(parsed["floorNos"], [1, 2])
        self.assertEqual(parsed["floorIds"], {"1": "111", "2": "222"})
        self.assertEqual(parsed["hotFloors"], [{"floor": 1, "replies": 3, "text": "第一层 内容"}])
        self.assertEqual(
            parsed["images"],
            ["https://img.example/a.jpg", "https://img.example/real.jpg"],
        )
        self.assertEqual(parsed["imageCount"], 2)

    def test_qr_response_parsers(self) -> None:
        self.assertIsNone(tc.parse_qr_channel(""))
        self.assertIsNone(tc.parse_qr_channel("not json"))
        self.assertIsNone(tc.parse_qr_channel('{"channel_v":"{bad"}'))
        self.assertEqual(tc.parse_qr_channel('{"errno":1}'), {"errno": 1, "status": None, "v": ""})
        self.assertEqual(tc.parse_qr_channel('{"errno":0}'), {"errno": 0, "status": None, "v": ""})
        scanned = tc.parse_qr_channel(
            json.dumps({"errno": 0, "channel_v": json.dumps({"status": 1})})
        )
        self.assertEqual(scanned, {"errno": 0, "status": 1, "v": ""})
        confirmed = tc.parse_qr_channel(
            json.dumps({"errno": 0, "channel_v": json.dumps({"status": 0, "v": "tok"})})
        )
        self.assertEqual(confirmed, {"errno": 0, "status": 0, "v": "tok"})
        legacy = tc.parse_qr_channel(
            json.dumps({"errno": 0, "channel_v": json.dumps({"status": 2, "v": "tok2"})})
        )
        self.assertEqual(legacy, {"errno": 0, "status": 2, "v": "tok2"})
        obj = tc.parse_qr_channel(json.dumps({"channel_v": {"status": 1, "v": ""}}))
        self.assertEqual(obj, {"errno": 0, "status": 1, "v": ""})

        failed = tc.parse_qr_exchange(
            """{"errInfo":{"no":"310005","msg":"验证信息已过期，请重新验证"},'data':{"session":{"bduss":""}}}"""
        )
        self.assertEqual(failed["bduss"], "")
        self.assertIn("过期", failed["msg"])
        embedded = tc.parse_qr_exchange(
            'HTTP/1.1 200 OK\r\nSet-Cookie: BAIDUID=xx; path=/\r\n\r\n'
            '{"data":{"session":{"bduss":"abc123~def","stoken":"st9"}}}'
        )
        self.assertEqual(embedded, {"bduss": "abc123~def", "stoken": "st9", "msg": ""})
        header = tc.parse_qr_exchange(
            "HTTP/1.1 200 OK\r\nset-cookie: BDUSS=zzz999; path=/; domain=.baidu.com\r\n\r\n{}"
        )
        self.assertEqual(header["bduss"], "zzz999")
        single = tc.parse_qr_exchange("{'data': {'session': {'bduss': 'sq-123'}}}")
        self.assertEqual(single["bduss"], "sq-123")

    def test_protobuf_roundtrip(self) -> None:
        post = (
            tc.pb_int(1, 111)
            + tc.pb_int(3, 2)
            + tc.pb_int(19, 999)
            + tc.pb_int(13, 3)
            + tc.pb_msg(37, tc.pb_int(1, 5))
            + tc.pb_msg(5, tc.pb_str(2, "hello"))
            + tc.pb_msg(15, tc.pb_msg(2, tc.pb_int(1, 222)))
        )
        posts = tc.parse_page_response(tc.pb_msg(2, tc.pb_msg(6, post)))
        self.assertEqual(
            posts,
            [
                {
                    "id": 111,
                    "floor": 2,
                    "authorId": 999,
                    "likes": 5,
                    "replies": 3,
                    "subIds": [222],
                    "text": "hello",
                }
            ],
        )

        author = (
            tc.pb_int(2, 444)
            + tc.pb_str(3, "name")
            + tc.pb_str(4, "show")
            + tc.pb_str(5, "tb.1.portrait")
        )
        sub = (
            tc.pb_int(1, 333)
            + tc.pb_msg(2, tc.pb_str(2, "sub text"))
            + tc.pb_int(3, 1700)
            + tc.pb_int(6, 2)
            + tc.pb_msg(7, author)
            + tc.pb_msg(9, tc.pb_int(1, 7))
        )
        subs = tc.parse_floor_response(tc.pb_msg(2, tc.pb_msg(4, sub)))
        self.assertEqual(
            subs,
            [
                {
                    "id": 333,
                    "text": "sub text",
                    "floor": 2,
                    "agree": 7,
                    "time": 1700,
                    "author": {
                        "id": 444,
                        "name": "name",
                        "nameShow": "show",
                        "portrait": "tb.1.portrait",
                    },
                }
            ],
        )

        self.assertEqual(
            tc.parse_add_post_response(tc.pb_msg(2, tc.pb_str(3, "555"))),
            {"errno": 0, "errmsg": "", "pid": "555"},
        )
        rejected = tc.pb_msg(1, tc.pb_int(1, 4) + tc.pb_str(2, "blocked"))
        self.assertEqual(
            tc.parse_add_post_response(rejected),
            {"errno": 4, "errmsg": "blocked", "pid": ""},
        )

        floor_req = tc.encode_add_floor(
            tid="123", fid="999", kw="测试吧", content="hello", tbs="tbs1", bduss="B" * 48, name_show="小鱼"
        )
        top = tc.pb_fields(floor_req)
        self.assertEqual(len(top), 1)
        self.assertEqual(top[0]["no"], 1)
        fields = {field["no"]: field for field in tc.pb_fields(top[0]["b"]) if field["wire"] == 2}
        self.assertEqual(fields[19]["b"].decode(), "hello")
        self.assertEqual(fields[26]["b"].decode(), "999")
        self.assertEqual(fields[30]["b"].decode(), "测试吧")
        self.assertEqual(fields[45]["b"].decode(), "123")
        self.assertEqual(fields[55]["b"].decode(), "13")
        self.assertEqual(fields[58]["b"].decode(), "小鱼")


class TiebaHomeCase(unittest.TestCase):
    bduss = "A" * 48

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "home"
        cfg.ensure_layout(self.home)
        plugins.install_bin_shims(self.home)
        env = patch.dict(os.environ, {"MULTI_FREEHAND_HOME": str(self.home)})
        env.start()
        self.addCleanup(env.stop)

    def configure(self, server: RawServer, **extra) -> dict:
        account = {
            "title": "百度贴吧:default",
            "baseURL": server.base,
            "appURL": server.base,
            "passportURL": server.base,
            "requestGapMs": 0,
            "breakerMinutes": 30,
            "poll": {
                "enabled": True,
                "intervalMs": 60000,
                "replayUnread": False,
                "requestTimeoutS": 5,
            },
            **extra,
        }
        cfg.write_json(
            self.home / "states" / "plugins" / "tieba" / "config.json",
            {"accounts": {"default": account}},
        )
        if extra.get("_credential", True):
            channels.set_channel_credential(self.home, "tieba", "default", {"bduss": self.bduss})
        return account

    def bind_chat(self) -> dict:
        router = Router(self.home)
        self.addCleanup(router.close)
        with patch.object(plugins, "account_info", return_value=None):
            return router.create_chat("tieba", "default")


class TiebaVerifyAndSendTests(TiebaHomeCase):
    def test_help_is_self_contained(self) -> None:
        help_text = (REPO / "plugins/channel/tieba/skills/tieba/SKILL.md").read_text(encoding="utf-8")
        for needle in (
            "Each script takes one JSON object argument",
            "thread:<tid>",
            "floor:<tid>:<pid>",
            "floor:<tid>:<pid>:<subPid>",
            "mention:<tid>:<pid>",
            '"sent": true|false|"unknown"',
            "requestGapMs",
            "breakerMinutes",
            "poll.replayUnread",
            "states/plugins/tieba/accounts/<account>.json",
            "states/plugins/tieba/cooldown.json",
            "states/<chat-id>/recent-sends.json",
            "states/<chat-id>/messages.jsonl",
            "states/<chat-id>/followings.json",
            "followed by this account -> remind; everyone else -> queue",
            "refreshed at most once per",
            "24 hours",
            "login-start",
            "login-poll",
            "verify",
            "worker",
            "dms",
            "dm:<uid>",
            'scope="dm"',
            "imURL",
            "openssl",
            "ws://im.tieba.baidu.com:8000",
            "Private messages without a rule -> queue",
            "normalized private-message map",
        ):
            self.assertIn(needle, help_text)
        self.assertEqual(plugins.run_cli(self.home, "tieba", ["system"]).strip(), "")
        manifest = json.loads((REPO / "plugins/channel/tieba/plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["channel"]["label"], "百度贴吧")
        self.assertEqual(manifest["channel"]["login"], "qr")
        self.assertEqual(manifest["account"], ["python3", "runtime.py", "_account"])

    def test_verify_uses_cookie_jar_and_stores_hint(self) -> None:
        server = RawServer()
        self.addCleanup(server.close)
        server.routes[("GET", "/dc/common/tbs")] = {"is_login": 1, "tbs": "tbs-1"}
        server.routes[("GET", "/mo/q/newmoindex")] = {
            "data": {"id": 123, "name": "xiaoyu", "name_show": "小鱼"}
        }
        self.configure(server)
        self.assertEqual(
            channels.verify_channel_account(self.home, "tieba", "default"),
            {"ok": True, "account": "default", "uid": "123", "uname": "小鱼"},
        )
        tbs_calls = server.calls_for("/dc/common/tbs")
        self.assertEqual(len(tbs_calls), 1)
        cookie = next(
            value for key, value in tbs_calls[0]["headers"].items() if key.lower() == "cookie"
        )
        self.assertIn(f"BDUSS={self.bduss}", cookie)
        self.assertNotIn(self.bduss, tbs_calls[0]["path"])
        credential_file = (
            self.home / "states" / "plugins" / "tieba" / "accounts" / "default.json"
        )
        self.assertEqual(credential_file.stat().st_mode & 0o777, 0o600)
        stored = json.loads(credential_file.read_text(encoding="utf-8"))
        self.assertEqual(stored["bduss"], self.bduss)
        self.assertEqual(stored["uid"], "123")
        self.assertEqual(stored["name"], "小鱼")
        self.assertEqual(
            plugins.account_info(self.home, "tieba", "default"),
            {"name": "小鱼", "title": "百度贴吧:小鱼"},
        )
        inventory = next(
            item for item in channels.channel_inventory(self.home) if item["id"] == "tieba"
        )
        self.assertTrue(inventory["accounts"][0]["configured"])
        self.assertEqual(inventory["accounts"][0]["hint"], "123")

    def test_send_receipts_success_rejected_and_unknown(self) -> None:
        server = RawServer()
        self.addCleanup(server.close)
        server.routes[("GET", "/dc/common/tbs")] = {"is_login": 1, "tbs": "tbs-1"}
        server.routes[("GET", "/mo/q/newmoindex")] = {
            "data": {"id": 123, "name": "xiaoyu", "name_show": "小鱼"}
        }
        mode = {"value": "ok"}
        success = tc.pb_msg(2, tc.pb_str(3, "777"))
        rejected = tc.pb_msg(1, tc.pb_int(1, 4) + tc.pb_str(2, "blocked"))

        def add_post(query, body, headers):
            if mode["value"] == "ok":
                return success
            if mode["value"] == "rejected":
                return rejected
            return b"not-protobuf"

        server.routes[("POST", "/c/c/post/add")] = add_post
        self.configure(server)

        def send_once() -> dict:
            output = plugins.run_cli(
                self.home,
                "tieba",
                [
                    "send",
                    json.dumps(
                        {
                            "account": "default",
                            "target": "thread:123456",
                            "text": "hello",
                            "kw": "测试吧",
                            "fid": "999",
                        },
                        ensure_ascii=False,
                    ),
                ],
            )
            return json.loads(output)

        receipt = send_once()
        self.assertTrue(receipt["sent"])
        self.assertEqual(receipt["messageId"], "777")
        self.assertEqual(receipt["result"]["pid"], "777")
        for call in server.calls:
            self.assertNotIn(self.bduss, call["path"])
            self.assertNotIn(self.bduss, call["query"])
        post_calls = server.calls_for("/c/c/post/add")
        self.assertEqual(len(post_calls), 1)
        self.assertIn(self.bduss.encode(), post_calls[0]["body"])

        mode["value"] = "rejected"
        receipt = send_once()
        self.assertFalse(receipt["sent"])
        self.assertIn("rejected reply", receipt["error"])

        mode["value"] = "garbage"
        receipt = send_once()
        self.assertEqual(receipt["sent"], "unknown")
        self.assertTrue(receipt["unknownOutcome"])
        self.assertTrue(receipt["reviewRequired"])

    def test_send_rejects_invalid_target_and_oversized_text(self) -> None:
        server = RawServer()
        self.addCleanup(server.close)
        self.configure(server)
        with self.assertRaisesRegex(plugins.plugin_registry.PluginError, "target must be"):
            plugins.run_cli(
                self.home,
                "tieba",
                ["send", json.dumps({"account": "default", "target": "bad", "text": "hi"})],
            )
        with self.assertRaisesRegex(plugins.plugin_registry.PluginError, "at most 400"):
            plugins.run_cli(
                self.home,
                "tieba",
                [
                    "send",
                    json.dumps(
                        {
                            "account": "default",
                            "target": "thread:123",
                            "text": "x" * 401,
                            "kw": "吧",
                            "fid": "1",
                        }
                    ),
                ],
            )
        self.assertEqual(server.calls, [])

    def test_security_verification_trips_persistent_cooldown(self) -> None:
        server = RawServer()
        self.addCleanup(server.close)
        server.routes[("GET", "/dc/common/tbs")] = "<html>百度安全验证</html>"
        self.configure(server)
        with self.assertRaisesRegex(ValueError, "security verification"):
            channels.verify_channel_account(self.home, "tieba", "default")
        cooldown_file = self.home / "states" / "plugins" / "tieba" / "cooldown.json"
        self.assertEqual(cooldown_file.stat().st_mode & 0o777, 0o600)
        cooldown = json.loads(cooldown_file.read_text(encoding="utf-8"))
        self.assertGreater(cooldown["until"], 0)
        calls = len(server.calls)
        with self.assertRaisesRegex(ValueError, "cooldown"):
            channels.verify_channel_account(self.home, "tieba", "default")
        self.assertEqual(len(server.calls), calls)
        receipt = json.loads(
            plugins.run_cli(
                self.home,
                "tieba",
                [
                    "send",
                    json.dumps(
                        {
                            "account": "default",
                            "target": "thread:123",
                            "text": "hello",
                            "kw": "测试吧",
                            "fid": "999",
                        }
                    ),
                ],
            )
        )
        self.assertFalse(receipt["sent"])
        self.assertIn("cooldown", receipt["error"])
        self.assertEqual(len(server.calls), calls)

    def test_reply_sub_quotes_target_sub_post(self) -> None:
        server = RawServer()
        self.addCleanup(server.close)
        server.routes[("GET", "/dc/common/tbs")] = {"is_login": 1, "tbs": "tbs-1"}
        server.routes[("GET", "/mo/q/newmoindex")] = {"data": {"id": 1, "name": "me"}}
        self.configure(server)
        captured = {}

        def app_proto(path, payload):
            captured["path"] = path
            captured["payload"] = payload
            return tc.pb_msg(2, tc.pb_str(3, "888"))

        client = tc.TiebaClient(tieba.PDIR, "default", {
            "baseURL": server.base,
            "appURL": server.base,
            "requestGapMs": 0,
        })
        with patch.object(client, "app_proto", side_effect=app_proto):
            result = client.reply_sub(
                tid="123",
                kw="测试吧",
                fid="999",
                quote_id="456",
                sub_post_id="789",
                content="hello",
                reply_uid="42",
                reply_name="A(B)",
                reply_portrait="tb.1.p",
            )
        self.assertEqual(result["messageId"], "888")
        self.assertEqual(captured["path"], "/c/c/post/add?cmd=309731&format=protobuf")
        top = tc.pb_fields(captured["payload"])[0]
        fields = {field["no"]: field for field in tc.pb_fields(top["b"]) if field["wire"] == 2}
        self.assertEqual(fields[19]["b"].decode(), "回复 #(reply, tb.1.p, AB) :hello")
        self.assertEqual(fields[46]["b"].decode(), "456")
        self.assertEqual(fields[49]["b"].decode(), "456")
        self.assertEqual(fields[50]["b"].decode(), "789")
        self.assertEqual(fields[20]["b"].decode(), "42")


class TiebaQrLoginTests(TiebaHomeCase):
    def test_qr_login_pending_scanned_done(self) -> None:
        server = RawServer()
        self.addCleanup(server.close)
        png = b"\x89PNG\r\n\x1a\n" + b"x" * 300
        server.routes[("GET", "/v2/api/getqrcode")] = {"sign": "qr-sign"}
        server.routes[("GET", "/v2/api/qrcode")] = (200, {"Content-Type": "image/png"}, png)
        state = {"step": 0}

        def unicast(query, body, headers):
            state["step"] += 1
            if state["step"] == 1:
                return {"errno": 1}
            if state["step"] == 2:
                return {"errno": 0, "channel_v": json.dumps({"status": 1})}
            return {"errno": 0, "channel_v": json.dumps({"status": 0, "v": "qr-token"})}

        server.routes[("GET", "/channel/unicast")] = unicast

        def exchange(query, body, headers):
            query_values = urllib.parse.parse_qs(query)
            self.assertEqual(query_values["bduss"], ["qr-token"])
            return (
                200,
                {"Content-Type": "application/json", "Set-Cookie": f"BDUSS={self.bduss}; path=/; domain=.baidu.com"},
                "{'errno':0}",
            )

        server.routes[("GET", "/v3/login/main/qrbdusslogin")] = exchange
        server.routes[("GET", "/mo/q/newmoindex")] = {
            "data": {"id": 456, "name": "xiaoyu", "name_show": "小鱼"}
        }
        self.configure(server, _credential=False)

        started = channels.start_channel_login(self.home, "tieba", "default")
        self.assertTrue(started["session"])
        self.assertTrue(started["image"].startswith("data:image/png;base64,"))
        self.assertEqual(base64.b64decode(started["image"].split(",", 1)[1]), png)
        session = started["session"]
        self.assertEqual(channels.poll_channel_login(self.home, session), {"status": "pending"})
        self.assertEqual(channels.poll_channel_login(self.home, session), {"status": "scanned"})
        self.assertEqual(
            channels.poll_channel_login(self.home, session),
            {"status": "done", "uid": "456"},
        )
        credential_file = (
            self.home / "states" / "plugins" / "tieba" / "accounts" / "default.json"
        )
        self.assertEqual(credential_file.stat().st_mode & 0o777, 0o600)
        stored = json.loads(credential_file.read_text(encoding="utf-8"))
        self.assertEqual(stored["bduss"], self.bduss)
        self.assertEqual(stored["uid"], "456")
        self.assertEqual(stored["name"], "小鱼")
        self.assertGreater(stored["saved_at"], 0)
        inventory = next(
            item for item in channels.channel_inventory(self.home) if item["id"] == "tieba"
        )
        self.assertTrue(inventory["accounts"][0]["configured"])
        self.assertEqual(inventory["accounts"][0]["hint"], "456")
        with self.assertRaisesRegex(ValueError, "Unknown channel login session"):
            channels.poll_channel_login(self.home, session)

    def test_qr_login_expired_status(self) -> None:
        server = RawServer()
        self.addCleanup(server.close)
        server.routes[("GET", "/v2/api/getqrcode")] = {"sign": "qr-sign"}
        server.routes[("GET", "/v2/api/qrcode")] = (200, {"Content-Type": "image/png"}, b"x" * 300)
        server.routes[("GET", "/channel/unicast")] = {
            "errno": 0,
            "channel_v": json.dumps({"status": 3}),
        }
        self.configure(server, _credential=False)
        started = channels.start_channel_login(self.home, "tieba", "default")
        self.assertEqual(
            channels.poll_channel_login(self.home, started["session"]),
            {"status": "expired"},
        )


class TiebaPollTests(TiebaHomeCase):
    def at_row(
        self,
        pid: int,
        *,
        tid: str = "123456",
        sender: int = 555,
        timestamp: int = 1700000000,
        fname: str = "测试吧",
        fid: int = 999,
        is_floor: str = "1",
        content: str = "hello",
        name: str = "用户",
        portrait: str = "tb.1.p",
    ) -> dict:
        return {
            "fname": fname,
            "fid": fid,
            "thread_id": tid,
            "post_id": str(pid),
            "quote_pid": "0",
            "time": timestamp,
            "is_floor": is_floor,
            "type": "1",
            "content": content,
            "title": "标题",
            "replyer": {"id": sender, "name": name, "name_show": name, "portrait": portrait},
        }

    def make_server(self) -> RawServer:
        server = RawServer()
        self.addCleanup(server.close)
        server.routes[("GET", "/dc/common/tbs")] = {"is_login": 1, "tbs": "tbs-1"}
        server.routes[("GET", "/mo/q/newmoindex")] = {
            "data": {"id": 123, "name": "xiaoyu", "name_show": "小鱼"}
        }
        server.routes[("POST", "/c/f/forum/like")] = {
            "error_code": 0,
            "forum_list": {
                "non-gconforum": [{"id": 999, "name": "测试吧"}],
                "gconforum": [],
            },
            "has_more": 0,
        }
        server.routes[("POST", "/c/c/post/add")] = tc.pb_msg(2, tc.pb_str(3, "9001"))
        return server

    def test_poll_baseline_then_incremental_delivery_rules_and_archive(self) -> None:
        server = self.make_server()
        rows: list[dict] = [self.at_row(100, timestamp=100), self.at_row(101, timestamp=101)]
        server.routes[("POST", "/c/u/feed/atme")] = lambda query, body, headers: {"at_list": rows}
        account = self.configure(server)
        chat = self.bind_chat()
        agent_dir = cfg.agent_file(self.home, chat["id"]).parent
        state_dir = cfg.state_dir(self.home, chat["id"])
        delivery_rules = agent_dir / "delivery.md"
        self.assertIn("| peer | sender | mode |", delivery_rules.read_text(encoding="utf-8"))
        self.assertEqual(
            json.loads((state_dir / "recent-sends.json").read_text(encoding="utf-8")),
            {"sent": {}},
        )

        calls: list[tuple] = []

        def ensure_chat(*args, **kwargs):
            calls.append((args, kwargs))
            return {"id": f"turn-{len(calls)}"}

        with patch.object(common, "ensure_chat_receive", side_effect=ensure_chat):
            baseline = tieba._poll_account("default", account)
            self.assertTrue(baseline["baseline"])
            self.assertEqual(calls, [])
            state = json.loads((tieba.c.state_path(tieba.PDIR)).read_text(encoding="utf-8"))
            self.assertEqual(state["cursors"]["default:atme"]["pid"], 101)
            self.assertEqual(state["cursors"]["default:atme"]["time"], 101)
            archive = state_dir / "messages.jsonl"
            self.assertFalse(archive.exists())

            followings = state_dir / "followings.json"
            self.assertFalse(followings.exists())

            rows.append(self.at_row(102, timestamp=102, sender=555))
            result = tieba._poll_account("default", account)
            self.assertFalse(result["baseline"])
            self.assertEqual(result["count"], 1)
            self.assertEqual(len(calls), 1)
            args, kwargs = calls[0]
            self.assertEqual(args[0], "tieba")
            self.assertEqual(args[1], "default")
            self.assertEqual(args[2], "mention:123456:102")
            self.assertEqual(args[3], rows[-1])
            self.assertEqual(kwargs["delivery"], "remind")
            self.assertEqual(followings.stat().st_mode & 0o777, 0o600)
            saved_followings = json.loads(followings.read_text(encoding="utf-8"))
            self.assertEqual(saved_followings["account"], "default")
            self.assertEqual(saved_followings["forums"], [{"id": "999", "name": "测试吧"}])
            self.assertGreater(saved_followings["fetchedAt"], 0)
            like_calls = server.calls_for("/c/f/forum/like")
            self.assertEqual(len(like_calls), 1)
            self.assertIn(self.bduss.encode(), like_calls[0]["body"])
            records = [
                json.loads(line)
                for line in archive.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0]["id"], "102")
            self.assertEqual(records[0]["peer"], "mention:123456:102")
            self.assertEqual(records[0]["sender"], "555")
            self.assertEqual(records[0]["scope"], "mention")
            self.assertEqual(records[0]["delivery"], "remind")
            self.assertEqual(records[0]["raw"], rows[-1])

            calls.clear()
            delivery_rules.write_text(
                delivery_md({"mention:123456:103": {"777": "steer"}}), encoding="utf-8"
            )
            rows.append(self.at_row(103, timestamp=103, sender=777))
            tieba._poll_account("default", account)
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][1]["delivery"], "steer")
            self.assertEqual(len(server.calls_for("/c/f/forum/like")), 1)

            calls.clear()
            delivery_rules.write_text(
                delivery_md({"mention:123456:104": {"778": "none"}}), encoding="utf-8"
            )
            rows.append(self.at_row(104, timestamp=104, sender=778))
            result = tieba._poll_account("default", account)
            self.assertEqual(result["count"], 0)
            self.assertEqual(calls, [])
            records = [
                json.loads(line)
                for line in archive.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertEqual([record["id"] for record in records], ["102", "103", "104"])
            self.assertEqual([record["delivery"] for record in records], ["remind", "steer", "none"])

            calls.clear()
            rows.append(
                self.at_row(105, tid="222", timestamp=105, sender=556, fid=1000, fname="其他吧")
            )
            result = tieba._poll_account("default", account)
            self.assertEqual(result["count"], 1)
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][0][2], "mention:222:105")
            self.assertEqual(calls[0][1]["delivery"], "queue")
            records = [
                json.loads(line)
                for line in archive.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertEqual([record["delivery"] for record in records], ["remind", "steer", "none", "queue"])

            calls.clear()
            result = tieba._poll_account("default", account)
            self.assertEqual(result["count"], 0)
            self.assertEqual(calls, [])

    def test_replay_unread_first_poll_delivers_existing(self) -> None:
        server = self.make_server()
        rows = [self.at_row(100, timestamp=100), self.at_row(101, timestamp=101)]
        server.routes[("POST", "/c/u/feed/atme")] = {"at_list": rows}
        account = self.configure(
            server,
            poll={"enabled": True, "intervalMs": 60000, "replayUnread": True, "requestTimeoutS": 5},
        )
        self.bind_chat()
        calls: list[tuple] = []

        def ensure_chat(*args, **kwargs):
            calls.append((args, kwargs))
            return {"id": f"turn-{len(calls)}"}

        with patch.object(common, "ensure_chat_receive", side_effect=ensure_chat):
            result = tieba._poll_account("default", account)
        self.assertFalse(result["baseline"])
        self.assertEqual(result["count"], 2)
        self.assertEqual(len(calls), 2)
        self.assertEqual([call[0][2] for call in calls], ["mention:123456:100", "mention:123456:101"])
        self.assertEqual([call[1]["delivery"] for call in calls], ["remind", "remind"])

    def test_send_to_mention_uses_poll_cache_and_updates_recent_sends(self) -> None:
        server = self.make_server()
        row = self.at_row(102, timestamp=102, sender=555, is_floor="1")
        server.routes[("POST", "/c/u/feed/atme")] = lambda query, body, headers: {"at_list": [row]}
        account = self.configure(server)
        chat = self.bind_chat()
        common.save_state(
            tieba.PDIR,
            {
                "version": 1,
                "inbox": [],
                "outbox": [],
                "conversations": {},
                "cursors": {"default:atme": {"pid": 101, "time": 101}},
            },
        )
        calls: list[tuple] = []
        with patch.object(
            common,
            "ensure_chat_receive",
            side_effect=lambda *args, **kwargs: calls.append((args, kwargs)) or {"id": "turn-1"},
        ):
            tieba._poll_account("default", account)
            self.assertEqual(len(calls), 1)
            receipt = tieba.send("default", account, "mention:123456:102", {"text": "收到"})
        self.assertTrue(receipt["sent"])
        self.assertEqual(receipt["messageId"], "9001")
        recent = json.loads(
            (cfg.state_dir(self.home, chat["id"]) / "recent-sends.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(set(recent["sent"]), {"555"})
        self.assertIsInstance(recent["sent"]["555"], int)
        for call in server.calls:
            self.assertNotIn(self.bduss, call["path"])
            self.assertNotIn(self.bduss, call["query"])

    def test_receive_operation_delivers_raw_event_and_archives(self) -> None:
        server = self.make_server()
        row = self.at_row(100, timestamp=100)
        account = self.configure(server)
        chat = self.bind_chat()
        rules = cfg.agent_file(self.home, chat["id"]).parent / "delivery.md"
        state: dict = {}
        with patch.object(tieba.c, "account_of", return_value=("default", account)), patch.object(
            common, "ensure_chat_receive", return_value={"id": "turn-raw"}
        ) as route:
            first = tieba.execute("receive", {"event": row}, state, None)
            self.assertEqual(first, {"id": "turn-raw"})
            raw = route.call_args.args[3]
            self.assertEqual(raw, row)
            self.assertEqual(route.call_args.kwargs["delivery"], "remind")
            self.assertEqual(route.call_args.kwargs["description"], "hello")
            second = tieba.execute("receive", {"event": row}, state, None)
            self.assertEqual(second, {"duplicate": True, "id": "100"})

            rules.write_text(
                delivery_md({"mention:123456:101": {"555": "steer"}}), encoding="utf-8"
            )
            with patch.object(
                common, "ensure_chat_receive", return_value={"id": "turn-rule"}
            ) as routed:
                self.assertEqual(
                    tieba.execute("receive", {"event": self.at_row(101)}, state, None),
                    {"id": "turn-rule"},
                )
            self.assertEqual(routed.call_args.kwargs["delivery"], "steer")

            rules.write_text(
                delivery_md({"mention:123456:102": {"555": "none"}}), encoding="utf-8"
            )
            with patch.object(common, "ensure_chat_receive") as dropped:
                self.assertEqual(
                    tieba.execute("receive", {"event": self.at_row(102)}, state, None),
                    {"ignored": True},
                )
            dropped.assert_not_called()

            unfollowed = self.at_row(103, tid="222", fid=1000, fname="其他吧")
            with patch.object(
                common, "ensure_chat_receive", return_value={"id": "turn-other"}
            ) as routed:
                self.assertEqual(
                    tieba.execute("receive", {"event": unfollowed}, state, None),
                    {"id": "turn-other"},
                )
            self.assertEqual(routed.call_args.kwargs["delivery"], "queue")
        archive = cfg.state_dir(self.home, chat["id"]) / "messages.jsonl"
        records = [
            json.loads(line)
            for line in archive.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.assertEqual(
            [(record["id"], record["delivery"]) for record in records],
            [
                ("100", "remind"),
                ("100", "remind"),
                ("101", "steer"),
                ("102", "none"),
                ("103", "queue"),
            ],
        )


class TiebaFollowingsTests(TiebaHomeCase):
    def setUp(self) -> None:
        super().setUp()
        server = RawServer()
        self.addCleanup(server.close)
        self.configure(server)
        common.write_channel_credential(
            tieba.PDIR, "default", {"bduss": self.bduss, "uid": "123"}
        )
        self.bind_chat()
        self.client = tieba.client_for("default", {"appURL": server.base, "baseURL": server.base})

    def cache_path(self) -> Path:
        path = tieba.followings_path("default")
        self.assertIsNotNone(path)
        return path

    def write_cache(self, forums, fetched_at, attempted_at=0, uid="123"):
        path = self.cache_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "account": "default",
                    "uid": uid,
                    "fetchedAt": fetched_at,
                    "attemptedAt": attempted_at,
                    "forums": list(forums),
                }
            ),
            encoding="utf-8",
        )
        return path

    def test_fresh_cache_skips_remote_fetch(self) -> None:
        now = 100_000_000
        self.assertEqual(
            self.cache_path(),
            (self.home / "states" / self._chat_id() / "followings.json").resolve(),
        )
        self.write_cache([{"id": "999", "name": "测试吧"}], now - 1000, now - 1000)
        with patch.object(
            tieba, "_fetch_followings_page", side_effect=AssertionError("must not fetch")
        ):
            followed = tieba._followed_forums("default", self.client, now)
        self.assertEqual(followed, {"ids": {"999"}, "names": {"测试吧"}})

    def test_refreshes_after_one_day_and_paginates(self) -> None:
        now = 100_000_000
        stale = now - tieba.FOLLOWINGS_TTL_MS
        self.write_cache([{"id": "1", "name": "旧吧"}], stale, stale)
        pages = {
            1: ([{"id": "1", "name": "一吧"}, {"id": "2", "name": "二吧"}], True),
            2: ([{"id": "3", "name": "三吧"}], False),
        }
        calls: list[int] = []

        def fetch(client, page):
            calls.append(page)
            return pages[page]

        with patch.object(tieba, "_fetch_followings_page", side_effect=fetch):
            followed = tieba._followed_forums("default", self.client, now)
        self.assertEqual(calls, [1, 2])
        self.assertEqual(followed["ids"], {"1", "2", "3"})
        self.assertEqual(followed["names"], {"一吧", "二吧", "三吧"})
        path = self.cache_path()
        saved = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(saved["fetchedAt"], now)
        self.assertEqual(saved["attemptedAt"], now)
        self.assertEqual(len(saved["forums"]), 3)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        with patch.object(
            tieba, "_fetch_followings_page", side_effect=AssertionError("fresh cache must be reused")
        ):
            self.assertEqual(
                tieba._followed_forums(
                    "default", self.client, now + tieba.FOLLOWINGS_TTL_MS - 1
                ),
                followed,
            )

    def test_failed_refresh_keeps_previous_cache_and_retries_hourly(self) -> None:
        now = 100_000_000
        stale = now - tieba.FOLLOWINGS_TTL_MS - 1
        self.write_cache([{"id": "999", "name": "测试吧"}], stale, stale)
        err = io.StringIO()
        with patch.object(
            tieba, "_fetch_followings_page", side_effect=RuntimeError("offline")
        ), contextlib.redirect_stderr(err):
            followed = tieba._followed_forums("default", self.client, now)
        self.assertEqual(followed, {"ids": {"999"}, "names": {"测试吧"}})
        self.assertIn("offline", err.getvalue())
        saved = json.loads(self.cache_path().read_text(encoding="utf-8"))
        self.assertEqual(saved["fetchedAt"], stale)
        self.assertEqual(saved["attemptedAt"], now)
        self.assertEqual(saved["forums"], [{"id": "999", "name": "测试吧"}])
        with patch.object(
            tieba, "_fetch_followings_page", side_effect=AssertionError("throttled")
        ):
            self.assertEqual(
                tieba._followed_forums("default", self.client, now + 1000),
                followed,
            )
        with patch.object(
            tieba,
            "_fetch_followings_page",
            return_value=([{"id": "7", "name": "新吧"}], False),
        ) as retry:
            self.assertEqual(
                tieba._followed_forums("default", self.client, now + tieba.FOLLOWINGS_RETRY_MS),
                {"ids": {"7"}, "names": {"新吧"}},
            )
        retry.assert_called_once()

    def _chat_id(self) -> str:
        chat = cfg.find_chat(self.home, "tieba", "default")
        self.assertIsNotNone(chat)
        return chat["id"]


class TiebaUnboundFollowingsTests(TiebaHomeCase):
    def test_unbound_chat_defaults_to_queue_without_fetching(self) -> None:
        server = RawServer()
        self.addCleanup(server.close)
        account = self.configure(server)
        client = tieba.client_for("default", account)
        self.assertIsNone(tieba.followings_path("default"))
        with patch.object(
            tieba, "_fetch_followings_page", side_effect=AssertionError("must not fetch")
        ):
            followed = tieba._followed_forums("default", client, 100_000_000)
        self.assertEqual(followed, {"ids": set(), "names": set()})
        parsed = tieba._parse_event(
            {
                "thread_id": "123",
                "post_id": "456",
                "fid": 999,
                "fname": "测试吧",
                "replyer": {"id": 5},
            }
        )
        self.assertEqual(tieba._default_delivery(parsed, followed), "queue")


class TiebaImProtocolTests(unittest.TestCase):
    def test_rsa_public_key_and_encryption(self) -> None:
        modulus, exponent = tim.parse_public_key()
        self.assertEqual(modulus.bit_length(), 2048)
        self.assertEqual(exponent, 65537)
        cipher = tim.rsa_encrypt(b"K" * 31)
        self.assertEqual(len(cipher), 256)
        with self.assertRaisesRegex(ValueError, "too long"):
            tim.rsa_encrypt(b"x" * 246)

    def test_aes_ecb_roundtrip_and_frame_codec(self) -> None:
        key = bytes(range(32))
        self.assertEqual(len(tim.derive_ws_key(b"\x01" * 31)), 32)
        encrypted = tim.aes_encrypt(b"hello world", key)
        self.assertEqual(len(encrypted) % 16, 0)
        self.assertEqual(tim.aes_decrypt(encrypted, key), b"hello world")

        payload = b"\x08\x01proto-bytes"
        frame = tim.pack_frame(
            payload, tim.CMD_SEND_MSG, 123, aes_key=key, encrypt=True, compress=True
        )
        self.assertEqual(frame[0], 0xC8)
        self.assertEqual(int.from_bytes(frame[1:5], "big"), tim.CMD_SEND_MSG)
        self.assertEqual(int.from_bytes(frame[5:9], "big"), 123)
        flag, cmd, req_id, data = tim.unpack_frame(frame, key)
        self.assertEqual((flag, cmd, req_id, data), (0xC8, tim.CMD_SEND_MSG, 123, payload))

        plain = tim.pack_frame(payload, tim.CMD_INIT, 7, encrypt=False)
        self.assertEqual(plain[0], 0x08)
        self.assertEqual(tim.unpack_frame(plain)[3], payload)
        with self.assertRaisesRegex(ValueError, "too short"):
            tim.unpack_frame(b"\x08\x01")

    def test_init_request_and_response_parse(self) -> None:
        request = tim.encode_init_request("B" * 48, b"K" * 31)
        top = {field["no"]: field for field in tc.pb_fields(request) if field["wire"] == 2}
        self.assertEqual(top[1]["b"].decode(), "-|com.baidu.tieba22.15.1.0")
        data = {field["no"]: field for field in tc.pb_fields(top[2]["b"]) if field["wire"] == 2}
        self.assertEqual(data[1]["b"].decode(), "B" * 48)
        self.assertEqual(
            json.loads(data[2]["b"].decode()),
            {"_client_type": "2", "_client_version": "22.15.1.0"},
        )
        self.assertEqual(len(data[3]["b"]), 256)

        response = tc.pb_msg(
            2,
            tc.pb_msg(
                1, tc.pb_int(1, 3051500787) + tc.pb_int(20, 6) + tc.pb_int(21, 387535750870)
            )
            + tc.pb_msg(1, tc.pb_int(1, 3051476831) + tc.pb_int(20, 1) + tc.pb_int(21, 1))
            + tc.pb_msg(
                2, tc.pb_int(1, 2910000001) + tc.pb_str(2, "小鱼") + tc.pb_str(4, "tb.1.p")
            )
            + tc.pb_int(6, 2910000001),
        )
        parsed = tim.parse_init_response(response)
        self.assertEqual(
            parsed["user"], {"id": "2910000001", "name": "小鱼", "portrait": "tb.1.p"}
        )
        self.assertEqual(
            parsed["groups"][0],
            {"groupId": 3051500787, "groupType": 6, "lastMsgId": 387535750870},
        )

        rejected = tc.pb_msg(1, tc.pb_int(1, 1101) + tc.pb_str(2, "bad bduss"))
        with self.assertRaisesRegex(common.HttpError, "bad bduss") as caught:
            tim.parse_init_response(rejected)
        self.assertTrue(caught.exception.rejected)
        bad_user = tc.pb_msg(2, tc.pb_msg(2, tc.pb_int(1, 5)) + tc.pb_int(6, 4))
        with self.assertRaisesRegex(common.HttpError, "isUserAvailable"):
            tim.parse_init_response(bad_user)

    def test_group_message_and_send_message_codec(self) -> None:
        request = tim.encode_get_group_msg_request(3051500787, 387535750870)
        top = tc.pb_fields(request)
        self.assertEqual(top[0]["no"], 2)
        data = tc.pb_fields(top[0]["b"])
        group_mid = next(field for field in data if field["no"] == 6)
        mid = {field["no"]: field for field in tc.pb_fields(group_mid["b"])}
        self.assertEqual(mid[1]["v"], 3051500787)
        self.assertEqual(mid[2]["v"], 387535750870)
        gettype = next(field for field in data if field["no"] == 7)
        self.assertEqual(gettype["b"].decode(), "1")

        msg1 = (
            tc.pb_int(1, 387535750870)
            + tc.pb_int(3, 1)
            + tc.pb_str(5, "hello")
            + tc.pb_int(8, 1797723263)
            + tc.pb_msg(
                10,
                tc.pb_int(1, 2913164113)
                + tc.pb_str(2, "同的学啊")
                + tc.pb_str(4, "tb.1.sender"),
            )
        )
        msg2 = (
            tc.pb_int(1, 387535750871)
            + tc.pb_int(3, 30)
            + tc.pb_str(5, "我们互相关注啦")
        )
        private_group = (
            tc.pb_msg(1, tc.pb_int(1, 3051500787) + tc.pb_int(20, 6))
            + tc.pb_msg(2, msg1)
            + tc.pb_msg(2, msg2)
        )
        misc = tc.pb_msg(
            1, tc.pb_int(1, 9) + tc.pb_int(20, 8) + tc.pb_msg(2, tc.pb_int(1, 5))
        )
        empty = tc.pb_msg(1, tc.pb_msg(2, tc.pb_int(1, 6)))
        response = tc.pb_msg(
            2, tc.pb_msg(1, private_group) + tc.pb_msg(1, misc) + tc.pb_msg(1, empty)
        )
        groups = tim.parse_group_msg_response(response)
        self.assertEqual([group["groupId"] for group in groups], [3051500787, 9])
        self.assertEqual(
            groups[0]["messages"][0],
            {
                "id": "387535750870",
                "type": 1,
                "text": "hello",
                "time": 1797723263,
                "sender": {"id": "2913164113", "name": "同的学啊", "portrait": "tb.1.sender"},
            },
        )
        self.assertEqual(groups[0]["messages"][1]["type"], 30)
        rejected = tc.pb_msg(1, tc.pb_int(1, 9) + tc.pb_str(2, "denied"))
        with self.assertRaisesRegex(common.HttpError, "denied"):
            tim.parse_group_msg_response(rejected)

        send_request = tim.encode_send_msg_request(2913164113, "收到", 123456789)
        send_top = tc.pb_fields(send_request)[0]
        self.assertEqual(send_top["no"], 1)
        values = {field["no"]: field for field in tc.pb_fields(send_top["b"])}
        self.assertEqual(values[2]["v"], 2913164113)
        self.assertEqual(values[3]["v"], 1)
        self.assertEqual(values[4]["b"].decode(), "收到")
        self.assertEqual(values[6]["v"], 123456789)

        ok = tc.pb_msg(
            2,
            tc.pb_int(1, 387535750900)
            + tc.pb_int(2, 3051500787)
            + tc.pb_int(3, 123456789)
            + tc.pb_int(4, 2913164113)
            + tc.pb_int(5, 0),
        )
        self.assertEqual(
            tim.parse_send_response(ok),
            {
                "msgId": 387535750900,
                "groupId": 3051500787,
                "recordId": 123456789,
                "toUid": 2913164113,
                "toUserType": 0,
            },
        )
        blocked = tc.pb_msg(
            2, tc.pb_int(1, 1) + tc.pb_msg(6, tc.pb_int(1, 103) + tc.pb_str(2, "blocked"))
        )
        with self.assertRaisesRegex(common.HttpError, "blocked") as caught:
            tim.parse_send_response(blocked)
        self.assertTrue(caught.exception.rejected)
        with self.assertRaisesRegex(common.HttpError, "missing msgId"):
            tim.parse_send_response(tc.pb_msg(2, tc.pb_int(1, 0)))

    def test_im_client_init_pull_and_send_over_fake_websocket(self) -> None:
        secret = b"K" * 31
        aes_key = tim.derive_ws_key(secret)
        commands: list[int] = []
        decoded_requests: list[tuple[int, bytes]] = []
        responses: list[bytes] = []

        def build_response(
            cmd: int, req_id: int, payload: bytes, *, encrypt: bool = True, compress: bool = False
        ) -> bytes:
            return tim.pack_frame(
                payload, cmd, req_id, aes_key=aes_key, encrypt=encrypt, compress=compress
            )

        created: list = []

        class FakeWebSocket:
            def __init__(self, url, timeout=30.0, *, headers=None, read_timeout=None):
                self.url = url
                self.timeout = timeout
                self.headers = headers
                self.read_timeout = read_timeout
                self.closed = False
                self.pending: list[bytes] = []
                self.timeouts: list[float] = []
                created.append(self)

            def send_binary(self, frame: bytes) -> None:
                cmd = int.from_bytes(frame[1:5], "big")
                req_id = int.from_bytes(frame[5:9], "big")
                commands.append(cmd)
                if cmd != tim.CMD_INIT:
                    _flag, _cmd, _rid, decoded = tim.unpack_frame(frame, aes_key)
                    decoded_requests.append((cmd, decoded))
                payload = responses.pop(0)
                if cmd == tim.CMD_GET_GROUP_MSG:
                    self.pending.append(build_response(999, req_id + 100, b"push"))
                    self.pending.append(
                        build_response(cmd, req_id, payload, encrypt=True, compress=True)
                    )
                elif cmd == tim.CMD_INIT:
                    self.pending.append(build_response(cmd, req_id, payload, encrypt=False))
                else:
                    self.pending.append(build_response(cmd, req_id, payload))

            def recv_binary(self) -> bytes:
                return self.pending.pop(0)

            def settimeout(self, timeout: float) -> None:
                self.timeouts.append(timeout)

            def close(self) -> None:
                self.closed = True

        init_response = tc.pb_msg(
            2,
            tc.pb_msg(
                1, tc.pb_int(1, 3051500787) + tc.pb_int(20, 6) + tc.pb_int(21, 100)
            )
            + tc.pb_msg(2, tc.pb_int(1, 2910000001) + tc.pb_str(2, "小鱼"))
            + tc.pb_int(6, 2910000001),
        )
        group_response = tc.pb_msg(
            2,
            tc.pb_msg(
                1,
                tc.pb_msg(1, tc.pb_int(1, 3051500787) + tc.pb_int(20, 6))
                + tc.pb_msg(
                    2,
                    tc.pb_int(1, 101)
                    + tc.pb_int(3, 1)
                    + tc.pb_str(5, "hello")
                    + tc.pb_int(8, 1797723263)
                    + tc.pb_msg(
                        10, tc.pb_int(1, 2913164113) + tc.pb_str(2, "同的学啊")
                    ),
                )
                + tc.pb_msg(2, tc.pb_int(1, 99) + tc.pb_int(3, 1) + tc.pb_str(5, "old")),
            ),
        )
        send_response = tc.pb_msg(
            2,
            tc.pb_int(1, 102)
            + tc.pb_int(2, 3051500787)
            + tc.pb_int(3, 555)
            + tc.pb_int(4, 2913164113),
        )
        responses.extend([init_response, group_response, send_response])
        client = tc.TiebaClient(
            tieba.PDIR,
            "default",
            {"imURL": "ws://im.example:8000", "requestGapMs": 0, "poll": {"requestTimeoutS": 5}},
        )
        with patch.object(tim, "_new_ws_sec_key", return_value=secret), patch.object(
            tim, "WebSocket", side_effect=lambda *args, **kwargs: FakeWebSocket(*args, **kwargs)
        ), patch.object(client, "bduss", return_value="B" * 48):
            with tim.TiebaImClient(client) as im:
                messages = im.pull_messages(100)
                self.assertEqual(im.self_uid, "2910000001")
                self.assertEqual(im.private_group_id, 3051500787)
                self.assertEqual([message["id"] for message in messages], ["101"])
                self.assertEqual(messages[0]["text"], "hello")
                receipt = im.send_message("2913164113", "收到")
                self.assertEqual(receipt["messageId"], "102")
                self.assertEqual(receipt["groupId"], 3051500787)
        self.assertEqual(commands, [tim.CMD_INIT, tim.CMD_GET_GROUP_MSG, tim.CMD_SEND_MSG])
        self.assertEqual(len(created), 1)
        ws = created[0]
        self.assertEqual(ws.url, "ws://im.example:8000")
        self.assertEqual(ws.headers["Sec-WebSocket-Extensions"], "im_version=2.3")
        self.assertEqual(ws.read_timeout, 5.0)
        self.assertTrue(ws.closed)
        self.assertTrue(all(timeout >= 0 for timeout in ws.timeouts))
        pull_top = tc.pb_fields(decoded_requests[0][1])[0]
        self.assertEqual(pull_top["no"], 2)
        pull_data = tc.pb_fields(pull_top["b"])
        group_mid = next(field for field in pull_data if field["no"] == 6)
        mid_values = {field["no"]: field for field in tc.pb_fields(group_mid["b"])}
        self.assertEqual(mid_values[1]["v"], 3051500787)
        self.assertEqual(mid_values[2]["v"], 100)
        send_payload = decoded_requests[1][1]
        send_data = {field["no"]: field for field in tc.pb_fields(tc.pb_fields(send_payload)[0]["b"])}
        self.assertEqual(send_data[2]["v"], 2913164113)
        self.assertEqual(send_data[4]["b"].decode(), "收到")


class TiebaDmTests(TiebaHomeCase):
    def dm_message(
        self,
        mid: int,
        *,
        sender: int = 555,
        text: str = "hello",
        msg_type: int = 1,
        time: int = 1700000000,
        name: str = "用户",
        portrait: str = "tb.1.p",
    ) -> dict:
        return {
            "id": str(mid),
            "type": msg_type,
            "text": text,
            "time": time,
            "sender": {"id": str(sender), "name": name, "portrait": portrait},
        }

    def fake_im_patch(self, state: dict):
        class FakeIm:
            def __init__(self, client):
                self.client = client
                self.self_uid = "123"
                self.private_group_id = 3051500787

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def pull_messages(self, last_msg_id: int = 1):
                state["pull_calls"].append(last_msg_id)
                return [
                    dict(message)
                    for message in state["messages"]
                    if int(message["id"]) > last_msg_id
                ]

            def send_message(self, uid, text):
                state["sent"].append((str(uid), text))
                if state.get("send_error") is not None:
                    raise state["send_error"]
                return state.get("send_result") or {
                    "messageId": "9001",
                    "msgId": 9001,
                    "groupId": 3051500787,
                    "recordId": 123,
                    "toUid": str(uid),
                    "toUserType": 0,
                    "channel": "im",
                }

        return patch.object(tieba.tim, "TiebaImClient", FakeIm)

    def test_parse_send_target_accepts_uid_and_dm_prefix(self) -> None:
        self.assertEqual(tieba._parse_send_target("2913164113"), ("dm", ["2913164113"]))
        self.assertEqual(tieba._parse_send_target("dm:2913164113"), ("dm", ["2913164113"]))
        for bad in ("dm:", "dm:abc", "0"):
            with self.assertRaises(ValueError):
                tieba._parse_send_target(bad)

    def test_dm_poll_baseline_incremental_rules_and_archive(self) -> None:
        server = RawServer()
        self.addCleanup(server.close)
        account = self.configure(server)
        chat = self.bind_chat()
        agent_dir = cfg.agent_file(self.home, chat["id"]).parent
        state_dir = cfg.state_dir(self.home, chat["id"])
        delivery_rules = agent_dir / "delivery.md"
        state = {
            "messages": [
                self.dm_message(100, sender=123),
                self.dm_message(101, sender=555, msg_type=30, text="我们互相关注啦"),
                self.dm_message(102, sender=555, text="hello", time=1700000102),
                self.dm_message(103, sender=556, text="hi", time=1700000103),
            ],
            "pull_calls": [],
            "sent": [],
            "send_error": None,
            "send_result": None,
        }
        calls: list[tuple] = []

        def ensure_chat(*args, **kwargs):
            calls.append((args, kwargs))
            return {"id": f"turn-{len(calls)}"}

        with self.fake_im_patch(state), patch.object(
            common, "ensure_chat_receive", side_effect=ensure_chat
        ):
            baseline = tieba._poll_dms("default", account)
            self.assertTrue(baseline["baseline"])
            self.assertEqual(baseline["count"], 0)
            self.assertEqual(calls, [])
            self.assertEqual(state["pull_calls"], [1])
            saved = json.loads((tieba.c.state_path(tieba.PDIR)).read_text(encoding="utf-8"))
            self.assertEqual(saved["cursors"]["default:dm"]["msgId"], 103)
            archive = state_dir / "messages.jsonl"
            self.assertFalse(archive.exists())

            state["messages"].append(
                self.dm_message(104, sender=555, text="new", time=1700000104)
            )
            result = tieba._poll_dms("default", account)
            self.assertFalse(result["baseline"])
            self.assertEqual(result["count"], 1)
            self.assertEqual(state["pull_calls"], [1, 103])
            self.assertEqual(len(calls), 1)
            args, kwargs = calls[0]
            self.assertEqual(args[0], "tieba")
            self.assertEqual(args[1], "default")
            self.assertEqual(args[2], "555")
            self.assertEqual(
                args[3],
                {
                    "id": "104",
                    "type": 1,
                    "text": "new",
                    "time": 1700000104,
                    "sender": {"id": "555", "name": "用户", "portrait": "tb.1.p"},
                },
            )
            self.assertEqual(kwargs["delivery"], "queue")
            records = [
                json.loads(line)
                for line in archive.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0]["id"], "104")
            self.assertEqual(records[0]["peer"], "555")
            self.assertEqual(records[0]["sender"], "555")
            self.assertEqual(records[0]["scope"], "dm")
            self.assertEqual(records[0]["delivery"], "queue")
            self.assertEqual(records[0]["raw"], args[3])

            calls.clear()
            delivery_rules.write_text(
                delivery_md({"555": {"555": "steer"}}), encoding="utf-8"
            )
            state["messages"].append(
                self.dm_message(105, sender=555, text="steer me", time=1700000105)
            )
            tieba._poll_dms("default", account)
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][1]["delivery"], "steer")

            calls.clear()
            delivery_rules.write_text(delivery_md({"555": {"555": "none"}}), encoding="utf-8")
            state["messages"].append(
                self.dm_message(106, sender=555, text="dropped", time=1700000106)
            )
            result = tieba._poll_dms("default", account)
            self.assertEqual(result["count"], 0)
            self.assertEqual(calls, [])

            calls.clear()
            delivery_rules.write_text(delivery_md({}), encoding="utf-8")
            state["messages"].extend(
                [
                    self.dm_message(107, sender=123, text="mine", time=1700000107),
                    self.dm_message(
                        108, sender=555, msg_type=30, text="system", time=1700000108
                    ),
                    self.dm_message(109, sender=555, text="again", time=1700000109),
                ]
            )
            result = tieba._poll_dms("default", account)
            self.assertEqual(result["count"], 1)
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][0][2], "555")
            saved = json.loads((tieba.c.state_path(tieba.PDIR)).read_text(encoding="utf-8"))
            self.assertEqual(saved["cursors"]["default:dm"]["msgId"], 109)
            records = [
                json.loads(line)
                for line in archive.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertEqual(
                [record["id"] for record in records],
                ["104", "105", "106", "109"],
            )
            self.assertEqual(
                [record["delivery"] for record in records],
                ["queue", "steer", "none", "queue"],
            )

    def test_dm_replay_unread_first_poll_delivers_existing(self) -> None:
        server = RawServer()
        self.addCleanup(server.close)
        account = self.configure(
            server,
            poll={"enabled": True, "intervalMs": 60000, "replayUnread": True, "requestTimeoutS": 5},
        )
        self.bind_chat()
        state = {
            "messages": [
                self.dm_message(100, sender=123),
                self.dm_message(101, sender=555, msg_type=30, text="system"),
                self.dm_message(102, sender=555, text="hello", time=1700000102),
                self.dm_message(103, sender=556, text="hi", time=1700000103),
            ],
            "pull_calls": [],
            "sent": [],
            "send_error": None,
            "send_result": None,
        }
        calls: list[tuple] = []

        def ensure_chat(*args, **kwargs):
            calls.append((args, kwargs))
            return {"id": f"turn-{len(calls)}"}

        with self.fake_im_patch(state), patch.object(
            common, "ensure_chat_receive", side_effect=ensure_chat
        ):
            result = tieba._poll_dms("default", account)
        self.assertFalse(result["baseline"])
        self.assertEqual(result["count"], 2)
        self.assertEqual(state["pull_calls"], [1])
        self.assertEqual([call[0][2] for call in calls], ["555", "556"])
        self.assertEqual([call[1]["delivery"] for call in calls], ["queue", "queue"])

    def test_send_dm_receipts_and_recent_sends(self) -> None:
        server = RawServer()
        self.addCleanup(server.close)
        account = self.configure(server)
        chat = self.bind_chat()
        state_dir = cfg.state_dir(self.home, chat["id"])
        seed = common.channel_seed()
        seed["conversations"] = {
            "default:555": {
                "account": "default",
                "target": "555",
                "sender": "555",
                "scope": "dm",
                "lastAt": 1,
            }
        }
        common.save_state(tieba.PDIR, seed)
        state = {"messages": [], "pull_calls": [], "sent": [], "send_error": None, "send_result": None}
        with self.fake_im_patch(state):
            receipt = tieba.send("default", account, "555", {"text": "收到"})
            self.assertTrue(receipt["sent"])
            self.assertEqual(receipt["messageId"], "9001")
            self.assertEqual(receipt["target"], "555")
            self.assertEqual(state["sent"], [("555", "收到")])
            recent = json.loads(
                (state_dir / "recent-sends.json").read_text(encoding="utf-8")
            )
            self.assertIn("555", recent["sent"])

            explicit = tieba.send("default", account, None, {"target": "dm:555", "text": "再来"})
            self.assertTrue(explicit["sent"])
            self.assertEqual(state["sent"][-1], ("555", "再来"))
            recent = json.loads(
                (state_dir / "recent-sends.json").read_text(encoding="utf-8")
            )
            self.assertEqual(set(recent["sent"]), {"555"})

            state["send_error"] = tieba.c.HttpError(
                "Tieba rejected private message: 4 blocked", rejected=True
            )
            rejected = tieba.send("default", account, "555", {"text": "x"})
            self.assertFalse(rejected["sent"])
            self.assertIn("blocked", rejected["error"])

            state["send_error"] = tieba.c.HttpError(
                "Tieba IM request failed: TimeoutError: read timed out", rejected=False
            )
            unknown = tieba.send("default", account, "555", {"text": "y"})
            self.assertEqual(unknown["sent"], "unknown")
            self.assertTrue(unknown["unknownOutcome"])
            self.assertTrue(unknown["reviewRequired"])

            state["send_error"] = None
            state["send_result"] = {"groupId": 3051500787}
            unconfirmed = tieba.send("default", account, "555", {"text": "z"})
            self.assertEqual(unconfirmed["sent"], "unknown")

    def test_dms_operation_lists_messages_with_limit(self) -> None:
        server = RawServer()
        self.addCleanup(server.close)
        account = self.configure(server)
        state = {
            "messages": [
                self.dm_message(100, sender=555, text="a"),
                self.dm_message(101, sender=555, text="b"),
                self.dm_message(102, sender=555, text="c"),
            ],
            "pull_calls": [],
        }

        class FakeIm:
            def __init__(self, client):
                self.client = client

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def pull_messages(self, last_msg_id: int = 1):
                state["pull_calls"].append(last_msg_id)
                return list(state["messages"])

        with patch.object(tieba.c, "account_of", return_value=("default", account)), patch.object(
            tieba.tim, "TiebaImClient", FakeIm
        ):
            result = tieba.execute("dms", {"lastMsgId": 0, "limit": 2}, {}, None)
            self.assertEqual(state["pull_calls"], [1])
            self.assertEqual(result["account"], "default")
            self.assertEqual(result["count"], 2)
            self.assertEqual([message["id"] for message in result["messages"]], ["101", "102"])
            with self.assertRaisesRegex(ValueError, "at most 200"):
                tieba.execute("dms", {"limit": 201}, {}, None)

    def test_receive_operation_delivers_private_message_event(self) -> None:
        server = RawServer()
        self.addCleanup(server.close)
        account = self.configure(server)
        chat = self.bind_chat()
        archive = cfg.state_dir(self.home, chat["id"]) / "messages.jsonl"
        raw = {
            "id": "387535750870",
            "type": 1,
            "text": "hello",
            "time": 1797723264,
            "sender": {"id": "2913164113", "name": "同的学啊", "portrait": "tb.1.p"},
        }
        state: dict = {}
        with patch.object(
            tieba.c, "account_of", return_value=("default", account)
        ), patch.object(
            common, "ensure_chat_receive", return_value={"id": "turn-dm"}
        ) as route:
            first = tieba.execute("receive", {"event": raw}, state, None)
            self.assertEqual(first, {"id": "turn-dm"})
            self.assertEqual(route.call_args.args[2], "2913164113")
            self.assertEqual(route.call_args.kwargs["delivery"], "queue")
            self.assertEqual(route.call_args.kwargs["description"], raw["text"])
            self.assertEqual(state["inbox"][0]["scope"], "dm")
            self.assertEqual(state["inbox"][0]["sender"], "2913164113")
            second = tieba.execute("receive", {"event": raw}, state, None)
            self.assertEqual(second, {"duplicate": True, "id": "387535750870"})
            with self.assertRaisesRegex(ValueError, "valid private message"):
                tieba.execute(
                    "receive", {"event": {"scope": "dm", "id": "1", "text": "hi"}}, state, None
                )
        records = [
            json.loads(line)
            for line in archive.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.assertEqual(len(records), 2)
        self.assertEqual(records[0]["id"], "387535750870")
        self.assertEqual(records[0]["peer"], "2913164113")
        self.assertEqual(records[0]["sender"], "2913164113")
        self.assertEqual(records[0]["scope"], "dm")
        self.assertEqual(records[0]["delivery"], "queue")
        self.assertEqual(records[0]["raw"], raw)


if __name__ == "__main__":
    unittest.main()
