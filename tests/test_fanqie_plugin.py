import base64
import json
import os
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from multi_freehand.runtime import channels, config as cfg, plugin_registry, plugins, prompts
from multi_freehand.runtime.channel_workers import channel_worker_specs

PLUGIN_ROOT = Path(__file__).resolve().parents[1] / "plugins"
FANQIE_DIR = PLUGIN_ROOT / "channel/fanqie"
if str(FANQIE_DIR) not in sys.path:
    sys.path.insert(0, str(FANQIE_DIR))

import fanqie_client as fc  # noqa: E402
import fanqie_font  # noqa: E402
import fanqie_reading as fr  # noqa: E402
import fanqie_sign  # noqa: E402
import runtime as fanqie_runtime  # noqa: E402


def json_response(data, status=200, headers=None):
    body = json.dumps({"code": 0, "data": data}, ensure_ascii=False).encode("utf-8")
    return fc.Response(status, list(headers or []), body)


class FakeWebsite(fc.WebsiteClient):
    def __init__(self, handler):
        super().__init__(request_interval_s=0)
        self.handler = handler
        self.calls = []

    def _fetch(self, method, url, headers, body, timeout):
        self.calls.append({"method": method, "url": url, "headers": headers, "body": body})
        result = self.handler(method, url, headers, body)
        if isinstance(result, Exception):
            raise result
        return result


class FanqiePluginInstallTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "home"
        cfg.ensure_layout(self.home)

    def test_plugin_is_discovered_as_external_channel_and_web_configurable(self):
        plugin = plugin_registry.get_plugin(self.home, "fanqie")
        self.assertIsNotNone(plugin)
        self.assertEqual(plugin["kind"], "external")
        self.assertTrue(plugin["enabled"])
        self.assertIsNotNone(plugin["channel"])
        self.assertEqual(plugin["channel"]["label"], "番茄小说")
        self.assertEqual(plugin["channel"]["login"], "qr")
        self.assertEqual(plugin["account"], ["python3", "runtime.py", "_account"])
        self.assertNotIn("fanqie", plugins.tool_plugins_section(self.home))
        item = next(p for p in plugin_registry.plugin_inventory(self.home) if p["id"] == "fanqie")
        self.assertIn("accounts", item["configSchema"]["properties"])

        channels.add_channel_account(self.home, "fanqie", "default", "我的番茄")
        channels.set_channel_credential(self.home, "fanqie", "default", {"sessionid": "secret-session"})
        channel = next(c for c in channels.channel_inventory(self.home) if c["id"] == "fanqie")
        self.assertEqual(channel["label"], "番茄小说")
        self.assertEqual(channel["login"], "qr")
        self.assertEqual(channel["accounts"][0]["account"], "default")
        self.assertTrue(channel["accounts"][0]["configured"])
        self.assertNotIn("secret-session", json.dumps(channel, ensure_ascii=False))
        self.assertIn("fanqie-default", channel_worker_specs(self.home))

    def test_web_qr_login_uses_channel_runtime(self):
        channels.add_channel_account(self.home, "fanqie", "default")
        started_payload = {
            "account": "default",
            "login_id": "login-1",
            "key": "login-1",
            "status": "pending",
            "image": "data:image/png;base64,AA==",
        }
        with mock.patch(
            "multi_freehand.runtime.plugins.run_cli",
            return_value=json.dumps(started_payload),
        ) as run_cli:
            started = channels.start_channel_login(self.home, "fanqie", "default")
        self.assertEqual(started["image"], "data:image/png;base64,AA==")
        self.assertTrue(started["session"])
        self.assertEqual(run_cli.call_args[0][0:2], (self.home, "fanqie"))
        self.assertEqual(run_cli.call_args[0][2][0], "login-start")
        with mock.patch(
            "multi_freehand.runtime.plugins.run_cli",
            return_value=json.dumps({"account": "default", "status": "done"}),
        ) as poll_cli:
            result = channels.poll_channel_login(self.home, started["session"])
        self.assertEqual(result["status"], "done")
        self.assertEqual(poll_cli.call_args[0][2][0], "login-poll")

    def test_channel_prompt_only_for_bound_chat(self):
        record = {"kind": "chat", "channel": "fanqie", "account": "default"}
        prompt = plugins.channel_binding_prompt(self.home, record)
        self.assertIn("### fanqie", prompt)
        self.assertIn("番茄小说", prompt)
        self.assertIn("multi-freehand plugin fanqie search", prompt)
        self.assertNotIn("### fanqie", prompts.system_prompt(self.home))
        cfg.write_json(self.home / "runtime/plugins.json", {"fanqie": {"enabled": False}})
        disabled = plugins.channel_binding_prompt(self.home, record)
        self.assertIn("No channel plugin is registered for `fanqie`", disabled)

    def test_plugin_cli_runs_capabilities(self):
        env = dict(os.environ)
        env.update(
            MULTI_FREEHAND_HOME=str(self.home),
            PYTHONPATH=str(PLUGIN_ROOT.parent),
        )
        proc = subprocess.run(
            [sys.executable, "-m", "multi_freehand", "plugin", "fanqie", "capabilities", "{}"],
            env=env, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["mode"], "direct_website")
        self.assertIn("search", payload["public"])


class FanqieSignTests(unittest.TestCase):
    def test_sm3_vectors(self):
        self.assertEqual(fanqie_sign._sm3(b"abc").hex(),
                         "66c7f0f462eeedd9d1f2d46bdc10e4e24167c4875cf2f7a2297da02b8f4ba8e0")
        self.assertEqual(fanqie_sign._sm3(b"abcd" * 16).hex(),
                         "debe9ff92275b8a138604889c18e5a4d6fdb70e5387e5765293dcba39c0c5732")

    def test_sign_request_matches_reference_vector(self):
        headers = fanqie_sign.sign_request(
            "https://reading.snssdk.com/reading/bookapi/search/tab/v?aid=1967&device_id=1",
            '{"a":1}', now=1700000000000, nonce=bytes([1, 2, 3, 4]), random_value=42,
        )
        self.assertEqual(headers["x-argus"],
                         "8oH/md5Ww1h62dIQeNxXWSCnFbn+VVrzc9/h+z2vi2DJjkOAzam3DSQPIuCpjA3B/z3dE0LXCyuSQyZmwy/Pm2/cbai3GV2mw"
                         "+alxkFgT2QS5L1170pkKC7wX7WUtVhPingKZIfdUNHq6qb+ey2wLGu1hUnlr+qJ0a9nBB1ANTkXMQJJ2eFVuL+QZXAU+t5"
                         "33I0nrJIziccNLfg88WMOmMMVrzehCpyyieHkH2ruCRrGb4FjSvurupOIsfdHQEdkNy0=")
        self.assertEqual(headers["x-ladon"], "AQIDBKM7Y7bWnOIUXmTybD6/MpGbuge4sBwUJsyHVivhtMsH")
        self.assertEqual(headers["x-khronos"], "1700000000")
        self.assertEqual(headers["x-ss-req-ticket"], "1700000000000")
        self.assertEqual(headers["X-SS-STUB"], "bb6cb5c68df4652941caf652a366f2d8")


class FanqieClientTests(unittest.TestCase):
    def test_font_decrypt(self):
        self.assertEqual(fanqie_font.decrypt_text("\ue4de\ue4fc"), "一时")
        self.assertEqual(fanqie_font.decrypt_text("普通"), "普通")

    def test_initial_state_and_plain_text(self):
        state = fc.initial_state('x window.__INITIAL_STATE__={"x":"a;\\"b}","y":[{}]};process.exit()')
        self.assertEqual(state, {"x": 'a;"b}', "y": [{}]})
        with self.assertRaises(fc.ApiError) as raised:
            fc.initial_state("window.__INITIAL_STATE__=process.exit();")
        self.assertEqual(raised.exception.code, 502)
        self.assertEqual(fc.plain_text("<p>你好<br>世界</p><script>x</script>&amp;"), "你好\n世界\n&")

    def test_detail_directory_and_chapter_decode(self):
        page_html = "window.__INITIAL_STATE__=" + json.dumps({
            "page": {"bookId": "42", "bookName": "测试书", "authorName": "作者", "abstract": "简介",
                     "thumbUrl": "cover", "wordNumber": "100", "creationStatus": "0",
                     "chapterTotal": "3", "lastChapterItemId": "9", "lastChapterTitle": "末章"},
        }) + ";"
        directory = {"chapterListWithVolume": [[
            {"itemId": "1", "title": "第一章", "order": 1, "wordNumber": "10"},
            {"itemId": "2", "title": "第二章", "order": 2, "wordNumber": "20"},
        ]], "volumeNameList": ["正文"]}
        chapter_html = "window.__INITIAL_STATE__=" + json.dumps({
            "reader": {"chapterData": {"itemId": "1", "bookId": "42", "title": "第一章",
                                        "content": "<p>\ue4de\ue4fc</p>", "chapterWordNumber": "2"}},
            "common": {"css": "font-family:DNMrHsV173Pd4pgy;"},
        }) + ";"

        def handler(method, url, headers, body):
            if "/page/42" in url:
                return fc.Response(200, [], page_html.encode())
            if "/directory/detail" in url:
                return json_response(directory)
            if "/reader/1" in url:
                return fc.Response(200, [], chapter_html.encode())
            raise AssertionError(url)

        client = FakeWebsite(handler)
        self.assertEqual(client.detail("42")["book_name"], "测试书")
        full = client.directory("42")
        self.assertEqual(full["book_id"], "42")
        self.assertEqual(full["chapters"][0]["item_id"], "1")
        self.assertEqual(full["chapters"][0]["volume"], "正文")
        self.assertEqual(full["volume_names"], ["正文"])
        simple = client.directory("42", simple=True)
        self.assertEqual(simple["chapters"][0], {"item_id": "1", "title": "第一章"})
        chapter = client.chapter("1")
        self.assertEqual(chapter["content"], "一时")
        self.assertEqual(chapter["completeness"], "website_visible_content")

    def test_chapter_rejects_locked_and_unknown_font(self):
        def make_client(chapter, css=""):
            page = "window.__INITIAL_STATE__=" + json.dumps(
                {"reader": {"chapterData": chapter}, "common": {"css": css}}
            ) + ";"
            return FakeWebsite(lambda *_: fc.Response(200, [], page.encode()))

        with self.assertRaises(fc.ApiError) as locked:
            make_client({"itemId": "1", "isChapterLock": True}).chapter("1")
        self.assertEqual(locked.exception.code, 403)
        with self.assertRaises(fc.ApiError) as font:
            make_client({"itemId": "1", "content": "<p>\ue4de</p>"}, "font-family:newFont;").chapter("1")
        self.assertEqual(font.exception.kind, "FONT_CHANGED")

    def test_novel_search_maps_official_endpoint(self):
        def handler(method, url, headers, body):
            self.assertIn("novel.snssdk.com/api/novel/channel/homepage/search/search/v1/", url)
            self.assertIn("q=%E6%B5%8B%E8%AF%95", url)
            self.assertIn("offset=10", url)
            return json_response({"ret_data": [{"book_id": "42", "title": "测试书"}], "offset": 20, "has_more": "1"})

        client = FakeWebsite(handler)
        result = client.search("测试", 3, 10)
        self.assertEqual(result["source"], "official_search")
        self.assertEqual(result["results"][0]["book_name"], "测试书")
        self.assertEqual(result["next_offset"], 20)
        self.assertTrue(result["has_more"])

        def last_page(method, url, headers, body):
            return json_response({"ret_data": [], "has_more": "0"})

        self.assertFalse(FakeWebsite(last_page).search("小说", 3, 0)["has_more"])
        with self.assertRaises(fc.ApiError):
            client.request("/", False, "https://example.com")

    def test_app_search_and_comments_use_signed_endpoints(self):
        def app_handler(method, url, headers, body):
            self.assertIn("reading.snssdk.com/reading/bookapi/search/tab/v", url)
            self.assertTrue(headers.get("x-argus"))
            self.assertTrue(headers.get("x-ladon"))
            response = {"code": 0, "search_tabs": [{
                "tab_type": 2, "passback": "next-cursor", "has_more": 1,
                "data": [{"book_data": [{"book_id": "7", "book_name": "听书", "title": "听书"}],
                          "use_recommend": 1}],
            }]}
            return fc.Response(200, [], json.dumps(response, ensure_ascii=False).encode())

        client = FakeWebsite(app_handler)
        result = client.search("听书", 2, 0)
        self.assertEqual(result["source"], "official_app_search")
        self.assertEqual(result["cursor"], "next-cursor")
        self.assertEqual(result["results"][0]["content_type"], 2)

        def comment_handler(method, url, headers, body):
            self.assertIn("/novel/commentapi/comment/list/42/v1", url)
            self.assertTrue(headers.get("x-argus"))
            self.assertIn(b'"group_id":"42"', body)
            data = {
                "common_list_info": {"total": 1, "cursor": "c2", "has_more": 1},
                "data_list": [{"comment": {
                    "comment_id": "9", "common": {"content": {"text": "好看"}, "create_timestamp": 123,
                                                  "user_info": {"base_info": {"user_name": "读者"}}},
                    "expand": {"score": 5}, "stat": {"digg_count": 3, "reply_count": 1},
                }}],
            }
            return json_response(data)

        comments = FakeWebsite(comment_handler).comments("42", 20, 0)
        self.assertEqual(comments["comments"][0]["text"], "好看")
        self.assertEqual(comments["cursor"], "c2")
        self.assertTrue(comments["has_more"])

    def test_rate_limit_sets_cooldown_and_retry_after(self):
        client = FakeWebsite(lambda *_: fc.Response(429, [("Retry-After", "2")], b""))
        with self.assertRaises(fc.ApiError) as raised:
            client.request("/page/1")
        self.assertEqual(raised.exception.code, 429)
        self.assertEqual(raised.exception.retry_after, 2)
        with self.assertRaises(fc.ApiError) as again:
            client.request("/page/1")
        self.assertEqual(again.exception.kind, "UPSTREAM_RATE_LIMIT")

    def test_connection_prefers_ipv6_and_falls_back_to_ipv4(self):
        infos = [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.1", 443)),
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2001:db8::1", 443, 0, 0)),
        ]
        attempts = []
        sockets = []

        class FakeSocket:
            def __init__(self, family, socktype, proto):
                self.family = family
                self.timeouts = []
                self.closed = False

            def settimeout(self, value):
                self.timeouts.append(value)

            def bind(self, addr):
                pass

            def connect(self, addr):
                attempts.append((self.family, addr))
                if self.family == socket.AF_INET6:
                    raise OSError("ipv6 unreachable")

            def close(self):
                self.closed = True

        def make_socket(family, socktype, proto):
            sock = FakeSocket(family, socktype, proto)
            sockets.append(sock)
            return sock

        with mock.patch.object(fc.socket, "getaddrinfo", return_value=infos), \
                mock.patch.object(fc.socket, "socket", side_effect=make_socket):
            result = fc._connect_any(("fanqienovel.com", 443), 5)

        self.assertEqual([family for family, _ in attempts], [socket.AF_INET6, socket.AF_INET])
        self.assertTrue(sockets[0].closed)
        self.assertIs(result, sockets[1])
        self.assertEqual(sockets[0].timeouts, [2.0])
        self.assertTrue(0 < sockets[1].timeouts[0] <= 5)
        self.assertEqual(sockets[1].timeouts[-1], 5)


class FanqieAccountTests(unittest.TestCase):
    PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jGZkAAAAASUVORK5CYII="

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.accounts = Path(tmp.name) / "accounts"

    def client(self, handler):
        return fc.AccountClient(fc.AccountStore(self.accounts), fetcher=handler, request_interval_s=0)

    def test_qr_login_preserves_cookies_and_verifies_session(self):
        def handler(method, url, headers, body, timeout=None):
            path = url.split("fanqienovel.com", 1)[1]
            if path.startswith("/main/writer/login"):
                return fc.Response(200, [], b"<html></html>")
            if "get_qrcode" in path:
                payload = {"message": "success", "data": {
                    "token": "private-qr-token", "qrcode": self.PNG,
                    "expire_time": 9999999999999,
                }}
                return fc.Response(200, [("Set-Cookie", "passport_csrf_token=csrf-test; Domain=fanqienovel.com; Path=/")],
                                   json.dumps(payload).encode())
            if "check_qrconnect" in path:
                self.assertEqual(headers.get("x-tt-passport-csrf-token"), "csrf-test")
                return fc.Response(302, [("Location", "/complete-login"), ("Set-Cookie", "prelogin=yes; Path=/")], b"")
            if path == "/complete-login":
                self.assertIn("prelogin=yes", headers.get("Cookie", ""))
                return fc.Response(302, [("Location", "/"), ("Set-Cookie", "sessionid=private-session; Path=/")], b"")
            if path == "/api/reader/book/progress":
                self.assertIn("sessionid=private-session", headers.get("Cookie", ""))
                return json_response([{"book_id": "1", "item_id": "2", "read_progress": 0.7}])
            raise AssertionError(url)

        client = self.client(handler)
        started = client.login_start("alice")
        self.assertEqual(started["status"], "waiting_scan")
        self.assertTrue(Path(started["qrcode_path"]).is_file())
        self.assertNotIn("private-qr-token", json.dumps(started))
        result = client.login_poll("alice", started["login_id"])
        self.assertEqual(result["status"], "connected")
        self.assertNotIn("private-session", json.dumps(result))
        self.assertEqual(client.store.read("alice")["cookies"]["sessionid"], "private-session")
        self.assertEqual(client.store.read("alice")["sessionid"], "private-session")
        self.assertEqual(client.status("alice")["status"], "connected")
        self.assertEqual(client.status("bob")["status"], "disconnected")

    def test_channel_sessionid_credential_is_compatible_with_cookie_state(self):
        store = fc.AccountStore(self.accounts)
        store.write("alice", {"sessionid": "flat-secret"})
        state = store.read("alice")
        self.assertEqual(state["sessionid"], "flat-secret")
        self.assertEqual(state["cookies"], {"sessionid": "flat-secret"})
        store.write("bob", {"cookies": {"sessionid": "qr-secret"}, "connected_at": "2026-01-01T00:00:00Z"})
        self.assertEqual(store.read("bob")["sessionid"], "qr-secret")

    def test_bookshelf_progress_and_highlights_are_isolated(self):
        store = fc.AccountStore(self.accounts)
        store.write("alice", {"cookies": {"sessionid": "alice-secret"}})
        store.write("bob", {"cookies": {"sessionid": "bob-secret"}})

        def handler(method, url, headers, body, timeout=None):
            account = "alice" if "alice-secret" in headers.get("Cookie", "") else "bob"
            book = "111111111111111111" if account == "alice" else "222222222222222222"
            if "/bookshelf/info/" in url:
                return json_response({"book_shelf_info": [{"book_id": book}, {"book_id": "3"}]})
            if "/book/progress" in url:
                return json_response([{"book_id": book, "item_id": "44", "index": 12,
                                       "read_progress": 0.2, "read_timestamp": 123}])
            if "/bookshelf/multidetail" in url:
                payload = json.loads(body.decode())
                self.assertEqual(str(payload["books"][0]["book_id"]), book)
                return json_response({"detail_list": [{"book_id": book, "book_name": f"{account} book"}]})
            if "/bookmark/personal_list/" in url:
                return json_response({
                    "personal_bookmark_data": [{"data": {"book_id": book, "book_name": f"{account} book"},
                                                 "underline_num": 2, "bookmark_num": 1, "notes_num": 0}],
                    "book_num": 1, "has_more": 0,
                })
            if "/bookmark/list/" in url:
                self.assertIn(f"book_id={book}", url)
                if "next_id=0" not in url and "offset=0" not in url:
                    raise AssertionError(url)
                return json_response({"bookmark_data": [
                    {"bookmark_id": "8", "book_id": book, "item_id": "44", "bookmark_form_type": 2,
                     "para_content": "划线原文", "item_info": {"title": "第1章"}, "line_pos": 2},
                    {"bookmark_id": "9", "book_id": book, "item_id": "44", "bookmark_form_type": 1,
                     "para_content": "书签"},
                ], "has_more": "0"})
            raise AssertionError(url)

        client = self.client(handler)
        alice = client.bookshelf("alice", 0, 1)
        bob = client.bookshelf("bob", 0, 1)
        self.assertEqual(alice["books"][0]["book_name"], "alice book")
        self.assertEqual(bob["books"][0]["book_name"], "bob book")
        self.assertEqual(alice["next_offset"], 1)
        self.assertTrue(alice["has_more"])
        self.assertEqual(client.progress("alice", "999")["records"], [])
        self.assertEqual(client.highlight_books("alice")["books"][0]["book_name"], "alice book")
        highlights = client.highlights("alice", "111111111111111111", 20)
        self.assertEqual(len(highlights["highlights"]), 1)
        self.assertEqual(highlights["highlights"][0]["text"], "划线原文")
        with self.assertRaises(fc.ApiError) as raised:
            client.bookshelf("unconnected")
        self.assertEqual(raised.exception.code, 401)

    def test_logout_clears_local_credentials(self):
        store = fc.AccountStore(self.accounts)
        store.write("alice", {"cookies": {"sessionid": "secret"}})
        client = self.client(lambda *_: SelfFail())
        self.assertEqual(client.logout("alice")["status"], "disconnected")
        self.assertEqual(client.status("alice")["status"], "disconnected")


def SelfFail():
    raise AssertionError("no request expected")


class FanqieRuntimeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "home"
        self.home.mkdir(parents=True, exist_ok=True)
        self.env = mock.patch.dict(os.environ, {"MULTI_FREEHAND_HOME": str(self.home)})
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_search_detail_directory_and_batch_ops(self):
        directory = {"chapterListWithVolume": [[
            {"itemId": "1", "title": "第一章", "order": 1, "wordNumber": "10"},
            {"itemId": "2", "title": "第二章", "order": 2, "wordNumber": "20"},
        ]], "volumeNameList": ["正文"]}

        def handler(method, url, headers, body):
            if "search/v1" in url:
                return json_response({"ret_data": [{"book_id": "42", "title": "测试书"}], "offset": 20, "has_more": True})
            if url.endswith("/page/42"):
                page = "window.__INITIAL_STATE__=" + json.dumps({"page": {"bookId": "42", "bookName": "测试书"}})
                return fc.Response(200, [], page.encode())
            if "/directory/detail" in url:
                return json_response(directory)
            if "/reader/1" in url or "/reader/2" in url:
                item = url.rsplit("/", 1)[-1]
                page = "window.__INITIAL_STATE__=" + json.dumps({
                    "reader": {"chapterData": {"itemId": item, "bookId": "42", "title": "章", "content": "<p>正文</p>"}},
                    "common": {"css": "font-family:DNMrHsV173Pd4pgy;"},
                })
                return fc.Response(200, [], page.encode())
            if "/reader/3" in url:
                page = "window.__INITIAL_STATE__=" + json.dumps({
                    "reader": {"chapterData": {"itemId": "3", "bookId": "99", "title": "别书", "content": "<p>正文</p>"}},
                    "common": {"css": ""},
                })
                return fc.Response(200, [], page.encode())
            raise AssertionError(url)

        fake = FakeWebsite(handler)
        with mock.patch.object(fanqie_runtime, "_website_client", lambda: fake):
            result = fanqie_runtime.execute("search", {"key": "测试", "offset": 10}, {}, None)
            self.assertEqual(result["results"][0]["book_name"], "测试书")
            self.assertEqual(fanqie_runtime.execute("detail", {"book_id": "42"}, {}, None)["book_name"], "测试书")
            page = fanqie_runtime.execute("directory", {"book_id": "42", "offset": 1, "limit": 1}, {}, None)
            self.assertEqual(page["chapters"][0]["item_id"], "2")
            self.assertEqual(page["next_offset"], None)
            by_query = fanqie_runtime.execute("directory", {"book_id": "42", "query": "二"}, {}, None)
            self.assertEqual(by_query["total"], 1)
            by_number = fanqie_runtime.execute("directory", {"book_id": "42", "chapter_number": 1}, {}, None)
            self.assertEqual(by_number["returned"], 1)
            batch = fanqie_runtime.execute("batch", {"book_id": "42", "item_ids": ["1", "2"]}, {}, None)
            self.assertEqual([chapter["item_id"] for chapter in batch["chapters"]], ["1", "2"])
            with self.assertRaises(fc.ApiError):
                fanqie_runtime.execute("batch", {"book_id": "42", "item_ids": ["3"]}, {}, None)
            with self.assertRaises(fc.ApiError):
                fanqie_runtime.execute("batch", {"book_id": "42",
                                                 "item_ids": [str(i) for i in range(1, 22)]}, {}, None)

    def test_login_status_mapping_and_account_ops(self):
        fake_account = mock.Mock()
        fake_account.login_start.return_value = {"account": "default", "login_id": "abc", "status": "waiting_scan",
                                                 "image": "data:image/png;base64,AA==", "key": "abc"}
        fake_account.login_poll.return_value = {"account": "default", "status": "connected"}
        fake_account.status.return_value = {"account": "default", "status": "disconnected"}
        fake_account.bookshelf.return_value = {"books": [], "total": 0}
        with mock.patch.object(fanqie_runtime, "_account_client", lambda: fake_account):
            start = fanqie_runtime.execute("login-start", {}, {}, None)
            self.assertEqual(start["status"], "pending")
            poll = fanqie_runtime.execute("login-poll", {"key": "abc"}, {}, None)
            self.assertEqual(poll["status"], "done")
            self.assertEqual(poll["upstream_status"], "connected")
            self.assertEqual(fanqie_runtime.execute("account-status", {}, {}, None)["status"], "disconnected")
            self.assertEqual(fanqie_runtime.execute("bookshelf", {"offset": 0, "limit": 5}, {}, None)["total"], 0)
            fake_account.bookshelf.assert_called_once_with("default", 0, 5)
            with self.assertRaises(fc.ApiError):
                fanqie_runtime.execute("login-poll", {}, {}, None)

    def test_channel_verify_account_profile_and_readonly_send(self):
        fake = mock.Mock()
        fake.status.return_value = {"account": "alice", "status": "connected"}
        with mock.patch.object(fanqie_runtime, "_account_client", lambda: fake):
            self.assertEqual(
                fanqie_runtime.verify("alice", {}),
                {"ok": True, "account": "alice", "status": "connected"},
            )
            self.assertEqual(
                fanqie_runtime.execute("verify", {"account": "alice"}, {}, None),
                {"ok": True, "account": "alice", "status": "connected"},
            )
            self.assertEqual(
                fanqie_runtime.account_profile("alice", {"title": "我的番茄"}),
                {"name": "我的番茄", "title": "番茄小说:我的番茄"},
            )
        fake.status.return_value = {"account": "alice", "status": "disconnected"}
        with mock.patch.object(fanqie_runtime, "_account_client", lambda: fake):
            with self.assertRaises(ValueError):
                fanqie_runtime.verify("alice", {})
            with self.assertRaises(ValueError):
                fanqie_runtime.account_profile("alice", {})
        receipt = fanqie_runtime.send_job("alice", {}, {"peer": "x", "message": {"text": "hi"}})
        self.assertIs(receipt["sent"], False)
        self.assertIn("只读", receipt["error"])

    def test_local_reading_ops(self):
        fake = FakeWebsite(lambda *_: (_ for _ in ()).throw(AssertionError("no network")))
        with mock.patch.object(fanqie_runtime, "_website_client", lambda: fake):
            saved = fanqie_runtime.execute("local-reading", {
                "action": "save", "book_id": "42", "book_name": "测试书", "status": "reading", "item_id": "1",
            }, {}, None)
            self.assertEqual(saved["book"]["status"], "reading")
            self.assertEqual(fanqie_runtime.execute("local-reading", {"action": "list"}, {}, None)["total"], 1)
            note = fanqie_runtime.execute("local-reading", {
                "action": "notes-add", "book_id": "42", "item_id": "1", "kind": "note", "thought": "想法",
            }, {}, None)["note"]
            self.assertEqual(note["kind"], "note")
            self.assertEqual(fanqie_runtime.execute("local-reading", {
                "action": "notes-list", "query": "想法",
            }, {}, None)["total"], 1)
            fanqie_runtime.execute("local-reading", {
                "action": "activity", "book_id": "42", "item_id": "1", "seconds": 30, "event_id": "evt-1",
            }, {}, None)
            stats = fanqie_runtime.execute("local-reading", {"action": "stats"}, {}, None)
            self.assertEqual(stats["seconds"], 30)
            self.assertEqual(stats["chapters_visited"], 1)
            export = fanqie_runtime.execute("local-reading", {"action": "backup-export"}, {}, None)
            preview = fanqie_runtime.execute("local-reading", {"action": "backup-preview", "content": export["content"]}, {}, None)
            self.assertEqual(preview["counts"]["books"]["kept"], 1)
            restored = fanqie_runtime.execute("local-reading", {"action": "backup-restore", "content": export["content"]}, {}, None)
            self.assertTrue(restored["restored"])
            with self.assertRaises(fc.ApiError):
                fanqie_runtime.execute("local-reading", {"action": "save", "book_id": "42", "status": "bad"}, {}, None)
            with self.assertRaises(fc.ApiError):
                fanqie_runtime.execute("local-reading", {"action": "notes-add", "book_id": "42", "item_id": "1",
                                                         "kind": "note"}, {}, None)


if __name__ == "__main__":
    unittest.main()
