"""Offline GitHub channel tests: normalization, verify, send receipts, polling, delivery, followings."""

from __future__ import annotations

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

spec = importlib.util.spec_from_file_location(
    "github_cli_tested", REPO / "plugins/channel/github/runtime.py"
)
github = importlib.util.module_from_spec(spec)
spec.loader.exec_module(github)
gc = github.tc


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
                    result = (404, {}, {"message": "Not Found"})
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
            headers = {"Content-Type": "text/plain; charset=utf-8", **headers}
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


def call_headers(call: dict[str, object]) -> dict[str, str]:
    return {key.lower(): value for key, value in call["headers"].items()}


class GithubParserTests(unittest.TestCase):
    def thread(
        self,
        *,
        thread_id: str = "100",
        repo: str = "octocat/Hello-World",
        subject_type: str = "Issue",
        number: int = 7,
        reason: str = "mention",
        latest: str | None = None,
        updated: str = "2026-12-20T00:00:00Z",
    ) -> dict:
        segment = "pulls" if subject_type == "PullRequest" else "issues"
        subject = {
            "title": "Bug report",
            "type": subject_type,
            "url": f"https://api.github.com/repos/{repo}/{segment}/{number}",
        }
        if latest is not None:
            subject["latest_comment_url"] = latest
        return {
            "id": thread_id,
            "repository": {"full_name": repo},
            "subject": subject,
            "reason": reason,
            "updated_at": updated,
            "unread": True,
        }

    def test_issue_comment_and_review_comment_events(self) -> None:
        issue_thread = self.thread(
            latest="https://api.github.com/repos/octocat/Hello-World/issues/comments/700?x=1"
        )
        ref = gc.parse_notification_ref(issue_thread)
        self.assertEqual(ref["repo"], "octocat/Hello-World")
        self.assertEqual(ref["number"], 7)
        self.assertEqual(ref["type"], "Issue")
        self.assertEqual(
            gc.classify_latest_url(ref["latest_comment_url"]), ("issue_comment", "700")
        )
        self.assertEqual(gc.event_id_for(issue_thread, ref), "100:issue_comment:700")
        comment = {
            "id": 700,
            "body": "hi @octocat",
            "user": {"login": "alice", "type": "User"},
            "created_at": "2026-12-20T00:01:00Z",
            "html_url": "https://github.com/octocat/Hello-World/issues/7#issuecomment-700",
        }
        event = gc.build_event(issue_thread, ref, "issue_comment", comment, "700")
        self.assertEqual(
            event,
            {
                "id": "100:issue_comment:700",
                "threadId": "100",
                "peer": "issue:octocat/Hello-World#7",
                "sender": "alice",
                "senderType": "User",
                "scope": "issue",
                "reason": "mention",
                "kind": "issue_comment",
                "type": "Issue",
                "repo": "octocat/Hello-World",
                "number": 7,
                "title": "Bug report",
                "body": "hi @octocat",
                "url": "https://github.com/octocat/Hello-World/issues/7#issuecomment-700",
                "createdAt": "2026-12-20T00:01:00Z",
                "updatedAt": "2026-12-20T00:00:00Z",
                "commentId": "700",
            },
        )

        review_thread = self.thread(
            subject_type="PullRequest",
            number=12,
            latest="https://api.github.com/repos/octocat/Hello-World/pulls/comments/55",
        )
        review_ref = gc.parse_notification_ref(review_thread)
        review_comment = {
            "id": 55,
            "body": "please fix",
            "user": {"login": "bob", "type": "User"},
            "created_at": "2026-12-20T00:02:00Z",
            "html_url": "https://github.com/octocat/Hello-World/pull/12#discussion_r55",
            "path": "app.py",
            "line": 10,
            "original_line": 12,
        }
        review_event = gc.build_event(review_thread, review_ref, "review_comment", review_comment, "55")
        self.assertEqual(review_event["id"], "100:review_comment:55")
        self.assertEqual(review_event["peer"], "review:octocat/Hello-World#12:55")
        self.assertEqual(review_event["scope"], "review")
        self.assertEqual(review_event["kind"], "review_comment")
        self.assertEqual(review_event["sender"], "bob")
        self.assertEqual(review_event["commentId"], "55")
        self.assertEqual(review_event["path"], "app.py")
        self.assertEqual(review_event["line"], 10)

    def test_subject_event_and_filters(self) -> None:
        thread = self.thread(
            subject_type="PullRequest", number=9, reason="review_requested"
        )
        ref = gc.parse_notification_ref(thread)
        self.assertEqual(gc.classify_latest_url(None), ("subject", ""))
        detail = {
            "id": 90,
            "title": "Improve docs",
            "body": "please review",
            "state": "open",
            "user": {"login": "octocat", "type": "User"},
            "html_url": "https://github.com/octocat/Hello-World/pull/9",
            "created_at": "2026-12-20T00:00:00Z",
            "updated_at": "2026-12-20T00:01:00Z",
        }
        event = gc.build_event(thread, ref, "subject", detail, "")
        self.assertEqual(event["id"], "100:subject:2026-12-20T00:00:00Z")
        self.assertEqual(event["peer"], "issue:octocat/Hello-World#9")
        self.assertEqual(event["scope"], "issue")
        self.assertEqual(event["kind"], "subject")
        self.assertEqual(event["sender"], "")
        self.assertEqual(event["title"], "Improve docs")
        self.assertEqual(event["body"], "please review")
        self.assertEqual(event["url"], "https://github.com/octocat/Hello-World/pull/9")

        commit_thread = self.thread(subject_type="Commit", reason="mention")
        self.assertIsNone(gc.parse_notification_ref(commit_thread))
        summary = gc.notification_summary(
            self.thread(thread_id="101", reason="subscribed", updated="2026-12-20T00:05:00Z")
        )
        self.assertEqual(
            summary,
            {
                "id": "101",
                "repo": "octocat/Hello-World",
                "type": "Issue",
                "number": 7,
                "title": "Bug report",
                "reason": "subscribed",
                "unread": True,
                "updatedAt": "2026-12-20T00:05:00Z",
                "url": "https://github.com/octocat/Hello-World/issues/7",
                "apiUrl": "https://api.github.com/repos/octocat/Hello-World/issues/7",
            },
        )
        self.assertEqual(gc.normalize_token(" tok "), "tok")
        with self.assertRaisesRegex(ValueError, "whitespace"):
            gc.normalize_token("a b")
        with self.assertRaisesRegex(ValueError, "required"):
            gc.normalize_token("")


class GithubHomeCase(unittest.TestCase):
    token = "ghp_" + "A" * 36

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "home"
        cfg.ensure_layout(self.home)
        plugins.install_bin_shims(self.home)
        env = patch.dict(os.environ, {"MULTI_FREEHAND_HOME": str(self.home)})
        env.start()
        self.addCleanup(env.stop)

    def configure(self, server: RawServer, *, login: str | None = "octocat", **extra) -> dict:
        poll = {
            "enabled": True,
            "intervalMs": 60000,
            "replayUnread": False,
            "requestTimeoutS": 5,
        }
        poll.update(extra.pop("poll", {}))
        account = {"title": "GitHub:default", "apiURL": server.base, "poll": poll, **extra}
        cfg.write_json(
            self.home / "states" / "plugins" / "github" / "config.json",
            {"accounts": {"default": account}},
        )
        value = {"token": self.token}
        if login:
            value["login"] = login
        common.write_channel_credential(github.PDIR, "default", value)
        return account

    def bind_chat(self) -> dict:
        router = Router(self.home)
        self.addCleanup(router.close)
        with patch.object(plugins, "account_info", return_value=None):
            return router.create_chat("github", "default")

    @staticmethod
    def make_thread(
        base: str,
        *,
        thread_id: str = "100",
        repo: str = "octocat/Hello-World",
        subject_type: str = "Issue",
        number: int = 7,
        reason: str = "mention",
        updated: str = "2026-12-20T00:00:00Z",
        comment_id: str | None = None,
        latest_kind: str = "issue_comment",
        title: str = "Bug report",
    ) -> dict:
        segment = "pulls" if subject_type == "PullRequest" else "issues"
        subject = {
            "title": title,
            "type": subject_type,
            "url": f"{base}/repos/{repo}/{segment}/{number}",
        }
        if comment_id is not None:
            if latest_kind == "review_comment":
                subject["latest_comment_url"] = f"{base}/repos/{repo}/pulls/comments/{comment_id}"
            elif latest_kind == "review":
                subject["latest_comment_url"] = (
                    f"{base}/repos/{repo}/pulls/{number}/reviews/{comment_id}"
                )
            else:
                subject["latest_comment_url"] = f"{base}/repos/{repo}/issues/comments/{comment_id}"
        return {
            "id": thread_id,
            "repository": {"full_name": repo},
            "subject": subject,
            "reason": reason,
            "updated_at": updated,
            "unread": True,
        }

    @staticmethod
    def add_issue_comment(
        server: RawServer,
        comment_id: str,
        sender: str,
        *,
        body: str | None = None,
        repo: str = "octocat/Hello-World",
        number: int = 7,
        updated: str = "2026-12-20T00:01:00Z",
    ) -> None:
        def route(query, raw_body, headers):
            return {
                "id": int(comment_id),
                "body": body if body is not None else f"comment {comment_id}",
                "user": {
                    "login": sender,
                    "type": "Bot" if sender.endswith("[bot]") else "User",
                },
                "created_at": updated,
                "html_url": (
                    f"https://github.com/{repo}/issues/{number}#issuecomment-{comment_id}"
                ),
            }

        server.routes[("GET", f"/repos/{repo}/issues/comments/{comment_id}")] = route


class GithubVerifyAndSendTests(GithubHomeCase):
    def test_help_is_self_contained(self) -> None:
        help_text = (REPO / "plugins/channel/github/skills/github/SKILL.md").read_text(encoding="utf-8")
        for needle in (
            "Each script takes one JSON object argument",
            "issue:<owner>/<repo>#<number>",
            "review:<owner>/<repo>#<number>:<comment_id>",
            '"sent": true|false|"unknown"',
            "poll.replayUnread",
            "states/plugins/github/accounts/<account>.json",
            "states/plugins/github/cooldown.json",
            "states/<chat-id>/messages.jsonl",
            "states/<chat-id>/followings.json",
            "followed by this account -> remind; everyone else -> queue",
            "refreshed at most once per",
            "24 hours",
            "classic personal access token",
            "fine-grained",
            "X-Poll-Interval",
            "If-Modified-Since",
            "verify",
            "worker",
        ):
            self.assertIn(needle, help_text)
        self.assertEqual(plugins.run_cli(self.home, "github", ["system"]).strip(), "")
        manifest = json.loads(
            (REPO / "plugins/channel/github/plugin.json").read_text(encoding="utf-8")
        )
        self.assertEqual(manifest["channel"]["label"], "GitHub")
        self.assertNotIn("login", manifest["channel"])
        self.assertEqual([field["key"] for field in manifest["channel"]["fields"]], ["token"])
        self.assertTrue(manifest["channel"]["fields"][0]["secret"])
        self.assertIn("scopes=notifications,repo", manifest["channel"]["create"]["url"])
        self.assertEqual(manifest["account"], ["python3", "runtime.py", "_account"])

    def test_verify_checks_user_and_notifications_and_stores_hint(self) -> None:
        server = RawServer()
        self.addCleanup(server.close)
        server.routes[("GET", "/user")] = (
            200,
            {"X-OAuth-Scopes": "notifications, repo"},
            {"login": "octocat", "id": 42, "name": "Octo Cat"},
        )
        server.routes[("GET", "/notifications")] = []
        self.configure(server, login=None)
        self.assertEqual(
            channels.verify_channel_account(self.home, "github", "default"),
            {
                "ok": True,
                "account": "default",
                "login": "octocat",
                "uid": "42",
                "name": "Octo Cat",
                "scopes": ["notifications", "repo"],
            },
        )
        paths = [call["path"] for call in server.calls]
        self.assertEqual(paths, ["/user", "/notifications"])
        for call in server.calls:
            headers = call_headers(call)
            self.assertEqual(headers["authorization"], f"Bearer {self.token}")
            self.assertNotIn(self.token, str(call["path"]))
            self.assertNotIn(self.token, str(call["query"]))
        self.assertIn("per_page=1", server.calls[1]["query"])
        credential_file = (
            self.home / "states" / "plugins" / "github" / "accounts" / "default.json"
        )
        self.assertEqual(credential_file.stat().st_mode & 0o777, 0o600)
        stored = json.loads(credential_file.read_text(encoding="utf-8"))
        self.assertEqual(stored["token"], self.token)
        self.assertEqual(stored["login"], "octocat")
        self.assertEqual(stored["uid"], "42")
        self.assertEqual(stored["name"], "Octo Cat")
        self.assertEqual(stored["scopes"], ["notifications", "repo"])
        self.assertGreater(stored["verified_at"], 0)
        self.assertEqual(
            plugins.account_info(self.home, "github", "default"),
            {"name": "octocat", "title": "GitHub:octocat"},
        )
        inventory = next(
            item for item in channels.channel_inventory(self.home) if item["id"] == "github"
        )
        self.assertTrue(inventory["accounts"][0]["configured"])
        self.assertEqual(inventory["accounts"][0]["title"], "GitHub:octocat")
        self.assertEqual(inventory["accounts"][0]["hint"], "octocat")
        self.assertNotIn(self.token, json.dumps(inventory))
        self.assertEqual(len(server.calls_for("/user")), 1)

        output = plugins.run_cli(
            self.home, "github", ["whoami", json.dumps({"account": "default"})]
        )
        whoami = json.loads(output)
        self.assertTrue(whoami["loggedIn"])
        self.assertEqual(whoami["login"], "octocat")
        self.assertEqual(whoami["uid"], "42")
        self.assertEqual(whoami["scopes"], ["notifications", "repo"])
        self.assertNotIn(self.token, output)

    def test_verify_rejects_fine_grained_notifications_access(self) -> None:
        server = RawServer()
        self.addCleanup(server.close)
        server.routes[("GET", "/user")] = {
            "login": "octocat",
            "id": 42,
            "name": "Octo Cat",
        }
        server.routes[("GET", "/notifications")] = (
            403,
            {},
            {"message": "Resource not accessible by personal access token"},
        )
        self.configure(server, login=None)
        with self.assertRaises(ValueError) as ctx:
            channels.verify_channel_account(self.home, "github", "default")
        message = str(ctx.exception)
        self.assertIn("classic personal access token", message)
        self.assertIn("fine-grained", message)
        self.assertNotIn(self.token, message)
        credential_file = (
            self.home / "states" / "plugins" / "github" / "accounts" / "default.json"
        )
        stored = json.loads(credential_file.read_text(encoding="utf-8"))
        self.assertNotIn("login", stored)

    def test_verify_reports_invalid_token(self) -> None:
        server = RawServer()
        self.addCleanup(server.close)
        server.routes[("GET", "/user")] = (401, {}, {"message": "Bad credentials"})
        self.configure(server, login=None)
        whoami = json.loads(
            plugins.run_cli(
                self.home, "github", ["whoami", json.dumps({"account": "default"})]
            )
        )
        self.assertFalse(whoami["loggedIn"])
        self.assertIn("HTTP 401", whoami["error"])
        with self.assertRaisesRegex(ValueError, "HTTP 401"):
            channels.verify_channel_account(self.home, "github", "default")

    def test_send_receipts_success_rejected_and_unknown(self) -> None:
        server = RawServer()
        self.addCleanup(server.close)
        mode = {"value": "ok"}

        def issue_comment(query, body, headers):
            if mode["value"] == "ok":
                return (
                    201,
                    {},
                    {
                        "id": 9001,
                        "html_url": "https://github.com/octocat/Hello-World/issues/7#issuecomment-9001",
                    },
                )
            if mode["value"] == "rejected":
                return (422, {}, {"message": "Validation Failed"})
            return (500, {}, {"message": "boom"})

        def review_reply(query, body, headers):
            if mode["value"] == "ok":
                return (
                    201,
                    {},
                    {
                        "id": 9002,
                        "html_url": "https://github.com/octocat/Hello-World/pull/7#discussion_r9002",
                    },
                )
            return (422, {}, {"message": "Validation Failed"})

        server.routes[("POST", "/repos/octocat/Hello-World/issues/7/comments")] = issue_comment
        server.routes[
            ("POST", "/repos/octocat/Hello-World/pulls/7/comments/55/replies")
        ] = review_reply
        self.configure(server)

        def send_once(target: str, text: str = "hello") -> dict:
            output = plugins.run_cli(
                self.home,
                "github",
                [
                    "send",
                    json.dumps({"account": "default", "target": target, "text": text}),
                ],
            )
            return json.loads(output)

        receipt = send_once("issue:octocat/Hello-World#7")
        self.assertTrue(receipt["sent"])
        self.assertEqual(receipt["messageId"], "9001")
        self.assertEqual(
            receipt["result"]["url"],
            "https://github.com/octocat/Hello-World/issues/7#issuecomment-9001",
        )
        issue_calls = server.calls_for("/repos/octocat/Hello-World/issues/7/comments")
        self.assertEqual(len(issue_calls), 1)
        headers = call_headers(issue_calls[0])
        self.assertEqual(headers["authorization"], f"Bearer {self.token}")
        self.assertEqual(json.loads(issue_calls[0]["body"]), {"body": "hello"})
        self.assertNotIn(self.token, str(issue_calls[0]["path"]))
        self.assertNotIn(self.token, str(issue_calls[0]["query"]))

        receipt = send_once("review:octocat/Hello-World#7:55")
        self.assertTrue(receipt["sent"])
        self.assertEqual(receipt["messageId"], "9002")
        review_calls = server.calls_for("/repos/octocat/Hello-World/pulls/7/comments/55/replies")
        self.assertEqual(len(review_calls), 1)
        self.assertEqual(json.loads(review_calls[0]["body"]), {"body": "hello"})

        mode["value"] = "rejected"
        receipt = send_once("issue:octocat/Hello-World#7")
        self.assertFalse(receipt["sent"])
        self.assertIn("HTTP 422", receipt["error"])
        self.assertIn("GitHub rejected send", receipt["error"])
        self.assertEqual(
            len(server.calls_for("/repos/octocat/Hello-World/issues/7/comments")), 2
        )

        mode["value"] = "error"
        receipt = send_once("issue:octocat/Hello-World#7")
        self.assertEqual(receipt["sent"], "unknown")
        self.assertTrue(receipt["unknownOutcome"])
        self.assertTrue(receipt["reviewRequired"])
        self.assertIn("HTTP 500", receipt["error"])
        self.assertEqual(
            len(server.calls_for("/repos/octocat/Hello-World/issues/7/comments")), 3
        )

    def test_send_rejects_invalid_target_text_and_image(self) -> None:
        server = RawServer()
        self.addCleanup(server.close)
        self.configure(server)
        with self.assertRaisesRegex(plugins.plugin_registry.PluginError, "target must be"):
            plugins.run_cli(
                self.home,
                "github",
                [
                    "send",
                    json.dumps({"account": "default", "target": "bad", "text": "hi"}),
                ],
            )
        with self.assertRaisesRegex(plugins.plugin_registry.PluginError, "at most 65536"):
            plugins.run_cli(
                self.home,
                "github",
                [
                    "send",
                    json.dumps(
                        {
                            "account": "default",
                            "target": "issue:octocat/Hello-World#7",
                            "text": "x" * 65537,
                        }
                    ),
                ],
            )
        with self.assertRaisesRegex(plugins.plugin_registry.PluginError, "text only"):
            plugins.run_cli(
                self.home,
                "github",
                [
                    "send",
                    json.dumps(
                        {
                            "account": "default",
                            "target": "issue:octocat/Hello-World#7",
                            "text": "hi",
                            "image": "x",
                        }
                    ),
                ],
            )
        self.assertEqual(server.calls, [])

    def test_rate_limit_cooldown_blocks_requests(self) -> None:
        server = RawServer()
        self.addCleanup(server.close)
        reset = int(common.now_ms() / 1000) + 120
        server.routes[("POST", "/repos/octocat/Hello-World/issues/7/comments")] = (
            403,
            {
                "X-RateLimit-Remaining": "0",
                "X-RateLimit-Reset": str(reset),
            },
            {"message": "API rate limit exceeded"},
        )
        self.configure(server)
        output = plugins.run_cli(
            self.home,
            "github",
            [
                "send",
                json.dumps(
                    {
                        "account": "default",
                        "target": "issue:octocat/Hello-World#7",
                        "text": "hello",
                    }
                ),
            ],
        )
        receipt = json.loads(output)
        self.assertFalse(receipt["sent"])
        self.assertIn("rate limit", receipt["error"])
        cooldown_file = (
            self.home / "states" / "plugins" / "github" / "cooldown.json"
        )
        self.assertEqual(cooldown_file.stat().st_mode & 0o777, 0o600)
        cooldown = json.loads(cooldown_file.read_text(encoding="utf-8"))
        self.assertGreater(cooldown["accounts"]["default"]["until"], common.now_ms())
        calls = len(server.calls)
        self.assertEqual(calls, 1)
        receipt = json.loads(
            plugins.run_cli(
                self.home,
                "github",
                [
                    "send",
                    json.dumps(
                        {
                            "account": "default",
                            "target": "issue:octocat/Hello-World#7",
                            "text": "hello",
                        }
                    ),
                ],
            )
        )
        self.assertFalse(receipt["sent"])
        self.assertIn("cooldown", receipt["error"])
        with self.assertRaisesRegex(ValueError, "cooldown"):
            channels.verify_channel_account(self.home, "github", "default")
        self.assertEqual(len(server.calls), calls)

    def test_list_and_thread_operations(self) -> None:
        server = RawServer()
        self.addCleanup(server.close)
        thread = self.make_thread(
            server.base,
            thread_id="100",
            number=7,
            comment_id="700",
        )
        issue = {
            "number": 7,
            "title": "Bug report",
            "state": "open",
            "body": "Something broke",
            "user": {"login": "alice"},
            "html_url": "https://github.com/octocat/Hello-World/issues/7",
            "created_at": "2026-12-19T00:00:00Z",
            "updated_at": "2026-12-20T00:00:00Z",
        }
        comments = [
            {
                "id": 700,
                "body": "hi @octocat",
                "user": {"login": "alice"},
                "created_at": "2026-12-20T00:01:00Z",
                "html_url": "https://github.com/octocat/Hello-World/issues/7#issuecomment-700",
            }
        ]
        review = {
            "id": 55,
            "body": "please fix",
            "user": {"login": "bob"},
            "path": "app.py",
            "line": 10,
            "created_at": "2026-12-20T00:02:00Z",
            "html_url": "https://github.com/octocat/Hello-World/pull/7#discussion_r55",
        }
        server.routes[("GET", "/notifications")] = [thread]
        server.routes[("GET", "/repos/octocat/Hello-World/issues/7")] = {
            **issue,
            "pull_request": {"url": "https://api.github.com/repos/octocat/Hello-World/pulls/7"},
        }
        server.routes[("GET", "/repos/octocat/Hello-World/issues/7/comments")] = comments
        server.routes[("GET", "/repos/octocat/Hello-World/pulls/comments/55")] = review
        self.configure(server)

        listed = json.loads(
            plugins.run_cli(
                self.home, "github", ["list", json.dumps({"account": "default", "all": True})]
            )
        )
        self.assertEqual(listed["account"], "default")
        self.assertEqual(listed["count"], 1)
        self.assertEqual(listed["threads"][0]["id"], "100")
        self.assertEqual(listed["threads"][0]["number"], 7)
        self.assertEqual(
            listed["threads"][0]["url"], "https://github.com/octocat/Hello-World/issues/7"
        )
        list_call = server.calls_for("/notifications")[0]
        self.assertIn("all=true", list_call["query"])

        read = json.loads(
            plugins.run_cli(
                self.home,
                "github",
                ["thread", json.dumps({"account": "default", "target": "octocat/Hello-World#7"})],
            )
        )
        self.assertEqual(read["repo"], "octocat/Hello-World")
        self.assertEqual(read["number"], 7)
        self.assertEqual(read["kind"], "pull")
        self.assertEqual(read["author"], "alice")
        self.assertEqual(read["body"], "Something broke")
        self.assertEqual(len(read["comments"]), 1)
        self.assertEqual(read["comments"][0]["id"], "700")
        self.assertEqual(read["comments"][0]["author"], "alice")

        read_review = json.loads(
            plugins.run_cli(
                self.home,
                "github",
                [
                    "thread",
                    json.dumps(
                        {
                            "account": "default",
                            "target": "review:octocat/Hello-World#7:55",
                        }
                    ),
                ],
            )
        )
        self.assertEqual(read_review["kind"], "pull")
        self.assertEqual(read_review["reviewComment"]["id"], "55")
        self.assertEqual(read_review["reviewComment"]["author"], "bob")
        self.assertEqual(read_review["reviewComment"]["path"], "app.py")


class GithubPollTests(GithubHomeCase):
    def test_poll_baseline_then_incremental_delivery_rules_and_archive(self) -> None:
        server = RawServer()
        self.addCleanup(server.close)
        items = [
            self.make_thread(
                server.base,
                thread_id="100",
                comment_id="700",
                updated="2026-12-20T00:00:00Z",
            )
        ]
        self.add_issue_comment(server, "700", "alice")
        self.add_issue_comment(server, "701", "alice")
        self.add_issue_comment(server, "702", "bob")
        self.add_issue_comment(server, "703", "carol")
        self.add_issue_comment(server, "704", "dave")
        self.add_issue_comment(server, "705", "octocat")

        def notifications_route(query, body, headers):
            return (
                200,
                {
                    "Last-Modified": "Sun, 20 Dec 2026 00:00:00 GMT",
                    "X-Poll-Interval": "60",
                },
                items,
            )

        server.routes[("GET", "/notifications")] = notifications_route
        server.routes[("GET", "/user/following")] = [{"login": "alice"}]
        account = self.configure(server)
        chat = self.bind_chat()
        agent_dir = cfg.agent_file(self.home, chat["id"]).parent
        state_dir = cfg.state_dir(self.home, chat["id"])
        delivery_rules = agent_dir / "delivery.md"
        self.assertIn("| peer | sender | mode |", delivery_rules.read_text(encoding="utf-8"))
        self.assertEqual(json.loads((state_dir / "recent-sends.json").read_text(encoding="utf-8")), {"sent": {}})

        calls: list[tuple] = []

        def ensure_chat(*args, **kwargs):
            calls.append((args, kwargs))
            return {"id": f"turn-{len(calls)}"}

        with patch.object(common, "ensure_chat_receive", side_effect=ensure_chat):
            baseline = json.loads(
                plugins.run_cli(
                    self.home, "github", ["poll", json.dumps({"account": "default"})]
                )
            )
        self.assertTrue(baseline["baseline"])
        self.assertEqual(baseline["count"], 0)
        self.assertEqual(calls, [])
        state = json.loads(github.c.state_path(github.PDIR).read_text(encoding="utf-8"))
        cursor = state["cursors"]["default:notifications"]
        self.assertEqual(cursor["lastUpdatedAt"], "2026-12-20T00:00:00Z")
        self.assertIn("100:issue_comment:700", cursor["seen"])
        followings = state_dir / "followings.json"
        self.assertFalse(followings.exists())
        archive = state_dir / "messages.jsonl"
        self.assertFalse(archive.exists())

        items.append(
            self.make_thread(
                server.base,
                thread_id="200",
                comment_id="701",
                updated="2026-12-20T00:01:00Z",
                reason="mention",
            )
        )
        with patch.object(common, "ensure_chat_receive", side_effect=ensure_chat):
            result = github._poll_account("default", account)
        self.assertFalse(result["baseline"])
        self.assertEqual(result["count"], 1)
        self.assertEqual(len(calls), 1)
        args, kwargs = calls[0]
        self.assertEqual(args[0], "github")
        self.assertEqual(args[1], "default")
        self.assertEqual(args[2], "issue:octocat/Hello-World#7")
        event = args[3]
        self.assertEqual(event["id"], "200:issue_comment:701")
        self.assertEqual(event["sender"], "alice")
        self.assertEqual(event["scope"], "issue")
        self.assertEqual(event["body"], "comment 701")
        self.assertEqual(kwargs["delivery"], "remind")
        self.assertEqual(followings.stat().st_mode & 0o777, 0o600)
        saved_followings = json.loads(followings.read_text(encoding="utf-8"))
        self.assertEqual(saved_followings["account"], "default")
        self.assertEqual(saved_followings["login"], "octocat")
        self.assertEqual(saved_followings["logins"], ["alice"])
        self.assertGreater(saved_followings["fetchedAt"], 0)
        self.assertEqual(len(server.calls_for("/user/following")), 1)
        records = [
            json.loads(line)
            for line in archive.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["id"], "200:issue_comment:701")
        self.assertEqual(records[0]["peer"], "issue:octocat/Hello-World#7")
        self.assertEqual(records[0]["sender"], "alice")
        self.assertEqual(records[0]["scope"], "issue")
        self.assertEqual(records[0]["delivery"], "remind")
        self.assertEqual(records[0]["raw"], event)

        calls.clear()
        delivery_rules.write_text(
            delivery_md({"issue:octocat/Hello-World#7": {"bob": "steer"}}), encoding="utf-8"
        )
        items.append(
            self.make_thread(
                server.base,
                thread_id="201",
                comment_id="702",
                updated="2026-12-20T00:02:00Z",
                reason="comment",
            )
        )
        with patch.object(common, "ensure_chat_receive", side_effect=ensure_chat):
            result = github._poll_account("default", account)
        self.assertEqual(result["count"], 1)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1]["delivery"], "steer")
        self.assertEqual(len(server.calls_for("/user/following")), 1)

        calls.clear()
        delivery_rules.write_text(
            delivery_md({"issue:octocat/Hello-World#7": {"carol": "none"}}), encoding="utf-8"
        )
        items.append(
            self.make_thread(
                server.base,
                thread_id="202",
                comment_id="703",
                updated="2026-12-20T00:03:00Z",
                reason="comment",
            )
        )
        with patch.object(common, "ensure_chat_receive", side_effect=ensure_chat):
            result = github._poll_account("default", account)
        self.assertEqual(result["count"], 0)
        self.assertEqual(calls, [])

        calls.clear()
        delivery_rules.write_text(delivery_md({}), encoding="utf-8")
        items.append(
            self.make_thread(
                server.base,
                thread_id="203",
                comment_id="704",
                updated="2026-12-20T00:04:00Z",
                reason="mention",
            )
        )
        with patch.object(common, "ensure_chat_receive", side_effect=ensure_chat):
            result = github._poll_account("default", account)
        self.assertEqual(result["count"], 1)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1]["delivery"], "queue")
        self.assertEqual(len(server.calls_for("/user/following")), 1)

        calls.clear()
        items.append(
            self.make_thread(
                server.base,
                thread_id="204",
                comment_id="705",
                updated="2026-12-20T00:05:00Z",
                reason="mention",
            )
        )
        with patch.object(common, "ensure_chat_receive", side_effect=ensure_chat):
            result = github._poll_account("default", account)
        self.assertEqual(result["count"], 0)
        self.assertEqual(calls, [])
        records = [
            json.loads(line)
            for line in archive.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.assertEqual(
            [record["id"] for record in records],
            [
                "200:issue_comment:701",
                "201:issue_comment:702",
                "202:issue_comment:703",
                "203:issue_comment:704",
            ],
        )
        self.assertEqual(
            [record["delivery"] for record in records],
            ["remind", "steer", "none", "queue"],
        )

        calls.clear()
        with patch.object(common, "ensure_chat_receive", side_effect=ensure_chat):
            result = github._poll_account("default", account)
        self.assertEqual(result["count"], 0)
        self.assertEqual(calls, [])
        state = json.loads(github.c.state_path(github.PDIR).read_text(encoding="utf-8"))
        self.assertEqual(
            state["cursors"]["default:notifications"]["lastUpdatedAt"],
            "2026-12-20T00:05:00Z",
        )

    def test_replay_unread_first_poll_delivers_existing(self) -> None:
        server = RawServer()
        self.addCleanup(server.close)
        items = [
            self.make_thread(
                server.base,
                thread_id="100",
                comment_id="700",
                updated="2026-12-20T00:00:00Z",
            ),
            self.make_thread(
                server.base,
                thread_id="101",
                comment_id="701",
                updated="2026-12-20T00:01:00Z",
            ),
        ]
        self.add_issue_comment(server, "700", "alice")
        self.add_issue_comment(server, "701", "alice")
        queries: list[str] = []

        def notifications_route(query, body, headers):
            queries.append(query)
            return (200, {"X-Poll-Interval": "60"}, items)

        server.routes[("GET", "/notifications")] = notifications_route
        server.routes[("GET", "/user/following")] = [{"login": "alice"}]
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
            result = github._poll_account("default", account)
        self.assertFalse(result["baseline"])
        self.assertEqual(result["count"], 2)
        self.assertEqual(len(calls), 2)
        self.assertEqual(
            [call[0][2] for call in calls],
            [
                "issue:octocat/Hello-World#7",
                "issue:octocat/Hello-World#7",
            ],
        )
        self.assertEqual([call[0][3]["id"] for call in calls], [
            "100:issue_comment:700",
            "101:issue_comment:701",
        ])
        self.assertEqual([call[1]["delivery"] for call in calls], ["remind", "remind"])
        self.assertNotIn("all=true", queries[0])
        state = json.loads(github.c.state_path(github.PDIR).read_text(encoding="utf-8"))
        self.assertEqual(
            state["cursors"]["default:notifications"]["lastUpdatedAt"],
            "2026-12-20T00:01:00Z",
        )
        calls.clear()
        with patch.object(common, "ensure_chat_receive", side_effect=ensure_chat):
            result = github._poll_account("default", account)
        self.assertEqual(result["count"], 0)
        self.assertEqual(calls, [])

    def test_poll_filters_reasons_repos_bots_and_subject_event(self) -> None:
        server = RawServer()
        self.addCleanup(server.close)
        items = [
            self.make_thread(
                server.base,
                thread_id="100",
                comment_id="700",
                reason="subscribed",
                updated="2026-12-20T00:01:00Z",
            ),
            self.make_thread(
                server.base,
                thread_id="101",
                repo="other/repo",
                comment_id="701",
                reason="mention",
                updated="2026-12-20T00:01:00Z",
            ),
            self.make_thread(
                server.base,
                thread_id="102",
                comment_id="702",
                reason="mention",
                updated="2026-12-20T00:01:00Z",
            ),
            self.make_thread(
                server.base,
                thread_id="103",
                subject_type="PullRequest",
                number=9,
                reason="review_requested",
                updated="2026-12-20T00:01:00Z",
                title="Improve docs",
            ),
            self.make_thread(
                server.base,
                thread_id="104",
                comment_id="704",
                reason="mention",
                updated="2026-12-20T00:01:00Z",
            ),
        ]
        self.add_issue_comment(server, "700", "alice")
        self.add_issue_comment(server, "701", "alice", repo="other/repo")
        self.add_issue_comment(server, "702", "dependabot[bot]")
        self.add_issue_comment(server, "704", "octocat")
        server.routes[("GET", "/notifications")] = items
        server.routes[("GET", "/user/following")] = []
        server.routes[("GET", "/repos/octocat/Hello-World/pulls/9")] = {
            "id": 90,
            "title": "Improve docs",
            "body": "please review",
            "state": "open",
            "user": {"login": "octocat"},
            "html_url": "https://github.com/octocat/Hello-World/pull/9",
            "created_at": "2026-12-20T00:00:00Z",
            "updated_at": "2026-12-20T00:01:00Z",
        }
        account = self.configure(
            server,
            poll={
                "enabled": True,
                "intervalMs": 60000,
                "replayUnread": False,
                "requestTimeoutS": 5,
                "reasons": ["mention", "review_requested"],
                "repos": ["octocat/Hello-World"],
                "ignoreBots": True,
            },
        )
        self.bind_chat()
        common.save_state(
            github.PDIR,
            {
                "version": 1,
                "inbox": [],
                "outbox": [],
                "conversations": {},
                "cursors": {
                    "default:notifications": {
                        "lastUpdatedAt": "2026-12-20T00:00:00Z",
                        "lastModified": "",
                        "seen": [],
                    }
                },
            },
        )
        calls: list[tuple] = []
        with patch.object(
            common,
            "ensure_chat_receive",
            side_effect=lambda *args, **kwargs: calls.append((args, kwargs)) or {"id": "turn-1"},
        ):
            result = github._poll_account("default", account)
        self.assertEqual(result["count"], 1)
        self.assertEqual(len(calls), 1)
        args, kwargs = calls[0]
        self.assertEqual(args[2], "issue:octocat/Hello-World#9")
        event = args[3]
        self.assertEqual(event["id"], "103:subject:2026-12-20T00:01:00Z")
        self.assertEqual(event["kind"], "subject")
        self.assertEqual(event["sender"], "")
        self.assertEqual(event["scope"], "issue")
        self.assertEqual(event["title"], "Improve docs")
        self.assertEqual(event["body"], "please review")
        self.assertEqual(kwargs["delivery"], "queue")
        state = json.loads(github.c.state_path(github.PDIR).read_text(encoding="utf-8"))
        self.assertEqual(
            state["cursors"]["default:notifications"]["lastUpdatedAt"],
            "2026-12-20T00:01:00Z",
        )

    def test_receive_operation_delivers_normalized_and_raw_notifications(self) -> None:
        server = RawServer()
        self.addCleanup(server.close)
        self.configure(server)
        chat = self.bind_chat()
        server.routes[("GET", "/user/following")] = [{"login": "alice"}]
        self.add_issue_comment(server, "800", "alice")
        rules = cfg.agent_file(self.home, chat["id"]).parent / "delivery.md"
        event = {
            "id": "200:issue_comment:701",
            "peer": "issue:octocat/Hello-World#7",
            "sender": "alice",
            "scope": "issue",
            "title": "Bug report",
            "body": "hello",
        }
        state: dict = {}
        with patch.object(github.c, "account_of", return_value=("default", self.configure(server))), patch.object(
            common, "ensure_chat_receive", return_value={"id": "turn-raw"}
        ) as route:
            first = github.execute("receive", {"event": event}, state, None)
            self.assertEqual(first, {"id": "turn-raw"})
            self.assertEqual(route.call_args.args[3], event)
            self.assertEqual(route.call_args.kwargs["delivery"], "remind")
            self.assertEqual(route.call_args.kwargs["description"], "hello")
            second = github.execute("receive", {"event": event}, state, None)
            self.assertEqual(second, {"duplicate": True, "id": "200:issue_comment:701"})
            self.assertEqual(route.call_count, 1)

            rules.write_text(
                delivery_md({"issue:octocat/Hello-World#7": {"alice": "steer"}}),
                encoding="utf-8",
            )
            steered = {**event, "id": "200:issue_comment:702", "body": "steer me"}
            with patch.object(
                common, "ensure_chat_receive", return_value={"id": "turn-rule"}
            ) as routed:
                self.assertEqual(
                    github.execute("receive", {"event": steered}, state, None),
                    {"id": "turn-rule"},
                )
            self.assertEqual(routed.call_args.kwargs["delivery"], "steer")

            rules.write_text(
                delivery_md({"issue:octocat/Hello-World#7": {"alice": "none"}}),
                encoding="utf-8",
            )
            dropped = {**event, "id": "200:issue_comment:703", "body": "drop me"}
            with patch.object(common, "ensure_chat_receive") as dropped_call:
                self.assertEqual(
                    github.execute("receive", {"event": dropped}, state, None),
                    {"ignored": True},
                )
            dropped_call.assert_not_called()

            rules.write_text(delivery_md({}), encoding="utf-8")
            thread = self.make_thread(
                server.base,
                thread_id="300",
                comment_id="800",
                updated="2026-12-20T00:06:00Z",
            )
            raw = github.execute("receive", {"event": thread}, state, None)
            self.assertEqual(raw, {"id": "turn-raw"})
        archive = cfg.state_dir(self.home, chat["id"]) / "messages.jsonl"
        records = [
            json.loads(line)
            for line in archive.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.assertEqual(
            [(record["id"], record["delivery"]) for record in records],
            [
                ("200:issue_comment:701", "remind"),
                ("200:issue_comment:701", "remind"),
                ("200:issue_comment:702", "steer"),
                ("200:issue_comment:703", "none"),
                ("300:issue_comment:800", "remind"),
            ],
        )
        self.assertEqual(records[0]["raw"], event)
        self.assertEqual(records[-1]["raw"]["body"], "comment 800")
        self.assertEqual(records[-1]["sender"], "alice")

    def test_poll_sends_if_modified_since_and_handles_304(self) -> None:
        server = RawServer()
        self.addCleanup(server.close)
        thread = self.make_thread(
            server.base,
            thread_id="100",
            comment_id="700",
            updated="2026-12-20T00:00:00Z",
        )
        seen_headers: list[dict[str, str]] = []

        def notifications_route(query, body, headers):
            lowered = {key.lower(): value for key, value in headers.items()}
            seen_headers.append(lowered)
            if len(seen_headers) == 1:
                return (
                    200,
                    {
                        "Last-Modified": "Sun, 20 Dec 2026 00:00:00 GMT",
                        "X-Poll-Interval": "60",
                    },
                    [thread],
                )
            return (
                304,
                {
                    "Last-Modified": "Sun, 20 Dec 2026 00:00:00 GMT",
                    "X-Poll-Interval": "120",
                },
                b"",
            )

        server.routes[("GET", "/notifications")] = notifications_route
        account = self.configure(server)
        self.bind_chat()
        baseline = github._poll_account("default", account)
        self.assertTrue(baseline["baseline"])
        self.assertEqual(baseline["pollIntervalS"], 60)
        result = github._poll_account("default", account)
        self.assertFalse(result["baseline"])
        self.assertEqual(result["count"], 0)
        self.assertEqual(result["pollIntervalS"], 120)
        self.assertEqual(len(seen_headers), 2)
        self.assertNotIn("if-modified-since", seen_headers[0])
        self.assertEqual(
            seen_headers[1].get("if-modified-since"), "Sun, 20 Dec 2026 00:00:00 GMT"
        )
        state = json.loads(github.c.state_path(github.PDIR).read_text(encoding="utf-8"))
        self.assertEqual(
            state["cursors"]["default:notifications"]["lastUpdatedAt"],
            "2026-12-20T00:00:00Z",
        )

    def test_receive_rejects_invalid_event(self) -> None:
        server = RawServer()
        self.addCleanup(server.close)
        account = self.configure(server)
        with patch.object(github.c, "account_of", return_value=("default", account)):
            with self.assertRaisesRegex(ValueError, "event is missing id"):
                github.execute("receive", {"event": {"peer": "issue:a/b#1"}}, {}, None)
            with self.assertRaisesRegex(ValueError, "target must be"):
                github.execute(
                    "receive",
                    {"event": {"id": "1", "peer": "bad"}},
                    {},
                    None,
                )


class GithubFollowingsTests(GithubHomeCase):
    def setUp(self) -> None:
        super().setUp()
        server = RawServer()
        self.addCleanup(server.close)
        self.configure(server)
        common.write_channel_credential(
            github.PDIR, "default", {"token": self.token, "login": "octocat"}
        )
        self.bind_chat()
        self.client = github.client_for(
            "default", {"apiURL": server.base, "poll": {"requestTimeoutS": 5}}
        )

    def cache_path(self) -> Path:
        path = github.followings_path("default")
        self.assertIsNotNone(path)
        return path

    def write_cache(self, logins, fetched_at, attempted_at=0, login="octocat"):
        path = self.cache_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "account": "default",
                    "login": login,
                    "fetchedAt": fetched_at,
                    "attemptedAt": attempted_at,
                    "logins": list(logins),
                }
            ),
            encoding="utf-8",
        )
        return path

    def chat_id(self) -> str:
        chat = cfg.find_chat(self.home, "github", "default")
        self.assertIsNotNone(chat)
        return chat["id"]

    def test_fresh_cache_skips_remote_fetch(self) -> None:
        now = 100_000_000
        self.assertEqual(
            self.cache_path(),
            (self.home / "states" / self.chat_id() / "followings.json").resolve(),
        )
        self.write_cache(["Alice", "bob"], now - 1000, now - 1000)
        with patch.object(
            github, "_fetch_followings_page", side_effect=AssertionError("must not fetch")
        ):
            followed = github._followed_logins("default", self.client, now)
        self.assertEqual(followed, {"alice", "bob"})

    def test_refreshes_after_one_day_and_paginates(self) -> None:
        now = 100_000_000
        stale = now - github.FOLLOWINGS_TTL_MS
        self.write_cache(["old"], stale, stale)
        pages = {
            1: (["Alice", "bob"], True),
            2: (["carol"], False),
        }
        calls: list[int] = []

        def fetch(client, page):
            calls.append(page)
            return pages[page]

        with patch.object(github, "_fetch_followings_page", side_effect=fetch):
            followed = github._followed_logins("default", self.client, now)
        self.assertEqual(calls, [1, 2])
        self.assertEqual(followed, {"alice", "bob", "carol"})
        path = self.cache_path()
        saved = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(saved["fetchedAt"], now)
        self.assertEqual(saved["attemptedAt"], now)
        self.assertEqual(saved["logins"], ["Alice", "bob", "carol"])
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        with patch.object(
            github, "_fetch_followings_page", side_effect=AssertionError("fresh cache must be reused")
        ):
            self.assertEqual(
                github._followed_logins(
                    "default", self.client, now + github.FOLLOWINGS_TTL_MS - 1
                ),
                followed,
            )

    def test_failed_refresh_keeps_previous_cache_and_retries_hourly(self) -> None:
        now = 100_000_000
        stale = now - github.FOLLOWINGS_TTL_MS - 1
        self.write_cache(["alice"], stale, stale)
        err = io.StringIO()
        with patch.object(
            github, "_fetch_followings_page", side_effect=RuntimeError("offline")
        ), contextlib.redirect_stderr(err):
            followed = github._followed_logins("default", self.client, now)
        self.assertEqual(followed, {"alice"})
        self.assertIn("offline", err.getvalue())
        saved = json.loads(self.cache_path().read_text(encoding="utf-8"))
        self.assertEqual(saved["fetchedAt"], stale)
        self.assertEqual(saved["attemptedAt"], now)
        self.assertEqual(saved["logins"], ["alice"])
        with patch.object(github, "_fetch_followings_page", side_effect=AssertionError("throttled")):
            self.assertEqual(
                github._followed_logins("default", self.client, now + 1000), followed
            )
        with patch.object(
            github,
            "_fetch_followings_page",
            return_value=(["new"], False),
        ) as retry:
            self.assertEqual(
                github._followed_logins(
                    "default", self.client, now + github.FOLLOWINGS_RETRY_MS
                ),
                {"new"},
            )
        retry.assert_called_once()


class GithubUnboundFollowingsTests(GithubHomeCase):
    def test_unbound_chat_defaults_to_queue_without_fetching(self) -> None:
        server = RawServer()
        self.addCleanup(server.close)
        account = self.configure(server)
        client = github.client_for("default", account)
        self.assertIsNone(github.followings_path("default"))
        with patch.object(
            github, "_fetch_followings_page", side_effect=AssertionError("must not fetch")
        ):
            followed = github._followed_logins("default", client, 100_000_000)
        self.assertEqual(followed, set())
        self.assertEqual(github._default_delivery("alice", followed), "queue")
        self.assertEqual(github._default_delivery("alice", {"alice"}), "remind")


if __name__ == "__main__":
    unittest.main()
