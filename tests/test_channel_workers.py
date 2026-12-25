"""Channel worker protocol, plugin bin shims, and Bilibili credential sandbox tests."""
from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from multi_freehand.runtime import config as cfg  # noqa: E402
from multi_freehand.runtime import plugin_registry, plugins  # noqa: E402

sys.path.insert(0, str(REPO / "plugins"))
from _shared import common  # noqa: E402


FAKE_CLI = """#!/usr/bin/env python3
import json, os, sys
if sys.argv[1:3] == ["config", "bind"]:
    cfg_file = os.environ.get("LARK_CHANNEL_CONFIG")
    cfg_dir = os.environ.get("LARKSUITE_CLI_CONFIG_DIR")
    if cfg_file and cfg_dir:
        with open(cfg_file, encoding="utf-8") as handle:
            data = json.load(handle)
        target = os.path.join(cfg_dir, "lark-channel")
        os.makedirs(target, exist_ok=True)
        with open(os.path.join(target, "config.json"), "w", encoding="utf-8") as handle:
            handle.write(json.dumps({"apps": [{"appId": data["accounts"]["app"]["id"]}]}))
    print(json.dumps({"ok": True}))
    sys.exit(0)
log = os.environ.get("FAKE_CLI_LOG")
if log:
    with open(log, "a", encoding="utf-8") as handle:
        handle.write(json.dumps({
            "argv": sys.argv[1:],
            "home": os.environ.get("HOME"),
            "lark_config_dir": os.environ.get("LARKSUITE_CLI_CONFIG_DIR"),
            "lark_channel": os.environ.get("LARK_CHANNEL"),
            "lark_app_id": os.environ.get("LARKSUITE_CLI_APP_ID"),
            "lark_app_secret": os.environ.get("LARKSUITE_CLI_APP_SECRET"),
        }) + "\\n")
mode = os.environ.get("FAKE_CLI_MODE", "ok")
if mode == "fail":
    print("boom", file=sys.stderr)
    sys.exit(3)
if os.environ.get("FAKE_CLI_ECHO_CRED"):
    path = os.path.join(os.environ.get("HOME", ""), ".bilibili-cli", "credential.json")
    cred = None
    if os.path.exists(path):
        with open(path, encoding="utf-8") as handle:
            cred = json.load(handle)
        cred["mode"] = oct(os.stat(path).st_mode & 0o777)
    print(json.dumps({"argv": sys.argv[1:], "home": os.environ.get("HOME"), "cred": cred}))
else:
    print(json.dumps({"code": 0, "data": {"message_id": "om_123"}}))
"""


class ReceiptStatusTests(unittest.TestCase):
    def test_receipt_status_maps_sent_values_and_nested_message_id(self) -> None:
        self.assertEqual(
            common.receipt_status({"sent": True, "data": {"message_id": "om_1"}}),
            ("ok", "om_1", None, None),
        )
        self.assertEqual(
            common.receipt_status({"sent": False, "error": "rejected", "exit_code": 2}),
            ("failed", None, "rejected", 2),
        )
        self.assertEqual(
            common.receipt_status({"sent": "unknown", "error": "network"})[0:3],
            ("unknown", None, "network"),
        )
        self.assertEqual(
            common.receipt_status({"sent": True, "messageId": "m-1", "exit_code": 0}),
            ("ok", "m-1", None, 0),
        )
        self.assertEqual(common.receipt_status({"sent": True})[0], "ok")
        self.assertEqual(common.receipt_status({})[0], "unknown")
        self.assertEqual(common.extract_message_id({"result": {"data": {"msg_key": "k-1"}}}), "k-1")
        self.assertEqual(common.extract_message_id({"msg_key": 7720764684741881007}), "7720764684741881007")
        self.assertIsNone(common.extract_message_id({"msg_key": True}))


class ReceiptContractTests(unittest.TestCase):
    def test_success_adds_contract_and_idempotency_metadata(self):
        state = {}
        receipt = common.send_receipt(
            "bili", "default",
            {
                "target": "comment:video:1", "text": "hello", "idempotencyKey": "comment-1",
                "provenance": {"source": "test", "evidence": "offline"},
            },
            state, lambda: {"messageId": "m-1", "ok": True},
            turn="turn-1", operation="comment",
        )
        self.assertTrue(receipt["sent"])
        self.assertEqual(receipt["messageId"], "m-1")
        self.assertEqual(receipt["schemaVersion"], 1)
        self.assertEqual(receipt["operation"], "comment")
        self.assertFalse(receipt["unknownOutcome"])
        self.assertFalse(receipt["reviewRequired"])
        self.assertFalse(receipt["retryable"])
        self.assertEqual(receipt["idempotencyKey"], "comment-1")
        self.assertEqual(receipt["provenance"]["source"], "test")
        self.assertIs(state["outbox"][0], receipt)

    def test_unconfirmed_transport_failure_requires_review(self):
        receipt = common.send_receipt(
            "bili", "default", {"target": "123", "text": "hello"}, {},
            lambda: (_ for _ in ()).throw(common.HttpError("timed out", rejected=False)),
        )
        self.assertEqual(receipt["sent"], "unknown")
        self.assertTrue(receipt["unknownOutcome"])
        self.assertTrue(receipt["reviewRequired"])
        self.assertFalse(receipt["retryable"])
        self.assertIsNone(receipt["idempotencyKey"])
        self.assertEqual(receipt["operation"], "send")

    def test_aggregate_normalizes_legacy_parts_and_preserves_details(self):
        aggregate = common.aggregate_receipts(
            [{"sent": True, "messageId": "m-1"}, {"sent": "unknown", "error": "timeout"}],
            2, operation="send",
        )
        self.assertEqual(aggregate["sent"], "unknown")
        self.assertEqual(aggregate["schemaVersion"], 1)
        self.assertEqual(aggregate["operation"], "send")
        self.assertTrue(aggregate["unknownOutcome"])
        self.assertTrue(aggregate["reviewRequired"])
        self.assertFalse(aggregate["retryable"])
        self.assertEqual(aggregate["messageIds"], ["m-1"])
        self.assertEqual(len(aggregate["parts"]), 2)
        self.assertEqual(aggregate["error"], "timeout")

    def test_success_replays_without_calling_sender(self):
        state: dict = {}
        calls: list[int] = []
        send = lambda: (calls.append(1) or {"messageId": "m-1"})
        first = common.send_receipt(
            "bili", "a", {"target": "comment:x", "text": "t", "idempotencyKey": "k"},
            state, send, operation="comment",
        )
        replay = common.send_receipt(
            "bili", "a", {"target": "comment:x", "text": "t", "idempotencyKey": "k"},
            state, send, operation="comment",
        )
        self.assertTrue(first["sent"])
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["messageId"], "m-1")
        self.assertEqual(len(calls), 1)

    def test_conflicting_idempotency_key_is_rejected_without_sending(self):
        state: dict = {}
        calls: list[int] = []
        send = lambda: (calls.append(1) or {"messageId": "m-1"})
        common.send_receipt(
            "bili", "a", {"target": "x", "text": "t", "idempotencyKey": "k"}, state, send,
        )
        conflict = common.send_receipt(
            "bili", "a", {"target": "y", "text": "t", "idempotencyKey": "k"}, state, send,
        )
        self.assertFalse(conflict["sent"])
        self.assertTrue(conflict["idempotencyConflict"])
        self.assertEqual(len(calls), 1)

    def test_unknown_result_is_not_resent(self):
        state: dict = {}
        calls: list[int] = []
        first = common.send_receipt(
            "bili", "a", {"target": "x", "text": "t", "idempotencyKey": "k"}, state,
            lambda: (calls.append(1) or {}),
        )
        replay = common.send_receipt(
            "bili", "a", {"target": "x", "text": "t", "idempotencyKey": "k"}, state,
            lambda: (calls.append(1) or {"messageId": "m"}),
        )
        self.assertEqual(first["sent"], "unknown")
        self.assertTrue(replay["replayBlocked"])
        self.assertEqual(len(calls), 1)

    def test_idempotency_key_must_be_nonempty_string(self):
        with self.assertRaises(ValueError):
            common.send_receipt("bili", "a", {"target": "x", "idempotencyKey": ""}, {}, lambda: {})
        with self.assertRaises(ValueError):
            common.send_receipt("bili", "a", {"target": "x", "idempotencyKey": 3}, {}, lambda: {})


class WorkerRetryContractTests(unittest.TestCase):
    def _run(self, runtime, *, send=None, receive_seconds=0.08):
        receive = lambda: time.sleep(receive_seconds)
        with patch.object(common, "runtime_command", side_effect=runtime):
            return common.run_channel_worker(
                "offline", "default", receive=receive, send=send, poll_interval=0.001,
            )

    def test_result_retry_is_bounded_and_does_not_take_another_job(self):
        actions: list[str] = []
        sent: list[dict] = []

        def runtime(payload, **_kwargs):
            actions.append(payload["action"])
            if payload["action"] == "channel_take_ready":
                return {"job": {"id": "job-1", "text": "hello"}}
            raise RuntimeError("runtime unavailable")

        def send(job):
            sent.append(job)
            return {"sent": True, "messageId": "msg-1"}

        with patch.object(common, "_WORKER_RETRY_MAX_ATTEMPTS", 3), patch.object(
            common, "_WORKER_RETRY_DEADLINE_S", 0.2
        ), patch.object(common, "_WORKER_RETRY_INITIAL_DELAY_S", 0.001):
            code = self._run(runtime, send=send)

        self.assertEqual(code, 0)
        self.assertEqual(len(sent), 1)
        self.assertEqual(actions.count("channel_take_ready"), 1)
        self.assertEqual(actions.count("channel_send_result"), 3)

    def test_retry_false_attempts_once_when_runtime_is_down(self):
        calls = 0

        def runtime(_payload, **_kwargs):
            nonlocal calls
            calls += 1
            raise RuntimeError("runtime unavailable")

        code = self._run(runtime, send=lambda _job: {"sent": True}, receive_seconds=0.05)
        self.assertEqual(code, 0)
        self.assertEqual(calls, 1)

    def test_result_retry_honors_wall_clock_deadline(self):
        result_calls = 0
        result_timeouts: list[float] = []

        def runtime(payload, **kwargs):
            nonlocal result_calls
            timeout = kwargs.get("timeout")
            if payload["action"] == "channel_send_result" and isinstance(timeout, (int, float)):
                result_timeouts.append(float(timeout))
            if payload["action"] == "channel_take_ready":
                return {"job": {"id": "job-1"}}
            result_calls += 1
            raise RuntimeError("runtime unavailable")

        started = time.monotonic()
        with patch.object(common, "_WORKER_RETRY_MAX_ATTEMPTS", 100), patch.object(
            common, "_WORKER_RETRY_DEADLINE_S", 0.01
        ), patch.object(common, "_WORKER_RETRY_INITIAL_DELAY_S", 0.001):
            self._run(runtime, send=lambda _job: {"sent": "unknown"}, receive_seconds=0.05)
        elapsed = time.monotonic() - started

        self.assertLess(result_calls, 100)
        self.assertLess(elapsed, 0.2)
        self.assertTrue(result_timeouts)
        self.assertLessEqual(max(result_timeouts), 0.011)

    def test_runtime_command_forwards_optional_timeout(self):
        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self):
                return b"{}"

        with patch.object(common.urllib.request, "urlopen", return_value=Response()) as urlopen:
            self.assertEqual(common.runtime_command({"action": "offline"}, timeout=0.125), {})
        self.assertEqual(urlopen.call_args.kwargs["timeout"], 0.125)


class PluginBinShimTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        cfg.ensure_layout(self.home)
        plugins.install_bin_shims(self.home)

    def _fake_cli(self, name: str) -> Path:
        directory = self.root / "fakebin"
        directory.mkdir(exist_ok=True)
        path = directory / name
        path.write_text(FAKE_CLI, encoding="utf-8")
        path.chmod(0o755)
        return path

    def test_bundled_manifests_install_executable_shims(self) -> None:
        bili_shim = self.home / "bin" / "bili"
        bili_python_shim = self.home / "bin" / "bili-python"
        lark_shim = self.home / "bin" / "lark-cli"
        for shim, script in (
            (bili_shim, "auth.py"),
            (bili_python_shim, "sdk.py"),
            (lark_shim, "auth.py"),
        ):
            self.assertTrue(shim.exists())
            self.assertFalse(shim.is_symlink())
            self.assertTrue(os.access(shim, os.X_OK))
            text = shim.read_text(encoding="utf-8")
            self.assertIn("MULTI_FREEHAND_CLI_SHIM=", text)
            self.assertIn(script, text)

    def test_bili_shim_uses_account_sandbox_credential_and_skips_self(self) -> None:
        fake = self._fake_cli("bili")
        credential_file = self.home / "states" / "plugins" / "bili" / "accounts" / "me.json"
        credential_file.parent.mkdir(parents=True, exist_ok=True)
        credential_file.write_text(
            json.dumps({"SESSDATA": "sess-1", "biliJct": "csrf-1", "buvid3": "bv-1", "DedeUserID": "999"}),
            encoding="utf-8",
        )
        cfg.write_json(
            self.home / "states" / "plugins" / "bili" / "config.json",
            {"accounts": {"me": {}}},
        )
        cfg.write_json(
            self.home / "states" / "chat-bili-me" / "record.json",
            {"id": "chat-bili-me", "kind": "chat", "channel": "bili", "account": "me"},
        )
        env = {
            "PATH": os.pathsep.join([str(self.home / "bin"), str(fake.parent), os.environ.get("PATH", "")]),
            "HOME": str(self.root / "global-home"),
            "MULTI_FREEHAND_HOME": str(self.home),
            "MULTI_FREEHAND_AGENT": "agent:chat-bili-me",
            "FAKE_CLI_ECHO_CRED": "1",
        }
        proc = subprocess.run(
            [str(self.home / "bin" / "bili"), "status"],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        result = json.loads(proc.stdout)
        sandbox_home = (self.home / "states" / "plugins" / "bili" / "cli-home" / "me").resolve()
        self.assertEqual(result["home"], str(sandbox_home))
        self.assertEqual(result["argv"], ["status"])
        self.assertEqual(result["cred"]["sessdata"], "sess-1")
        self.assertEqual(result["cred"]["bili_jct"], "csrf-1")
        self.assertEqual(result["cred"]["dedeuserid"], "999")
        self.assertEqual(result["cred"]["buvid3"], "bv-1")
        self.assertEqual(result["cred"]["mode"], "0o600")
        self.assertGreater(result["cred"]["saved_at"], time.time() - 60)

        proc = subprocess.run(
            [str(self.home / "bin" / "bili"), "status"],
            env={
                **env,
                "MULTI_FREEHAND_AGENT": "",
                "MULTI_FREEHAND_CHANNEL": "bili",
                "MULTI_FREEHAND_ACCOUNT": "me",
            },
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["home"], str(sandbox_home))

    def test_bili_shim_refuses_fallback_when_bound_credential_missing(self) -> None:
        fake = self._fake_cli("bili")
        cfg.write_json(
            self.home / "states" / "plugins" / "bili" / "config.json",
            {"accounts": {"me": {}}},
        )
        cfg.write_json(
            self.home / "states" / "chat-bili-me" / "record.json",
            {"id": "chat-bili-me", "kind": "chat", "channel": "bili", "account": "me"},
        )
        log = self.root / "fake-calls.jsonl"
        env = {
            "PATH": os.pathsep.join(
                [str(self.home / "bin"), str(fake.parent), os.environ.get("PATH", "")]
            ),
            "HOME": str(self.root / "global-home"),
            "MULTI_FREEHAND_HOME": str(self.home),
            "MULTI_FREEHAND_AGENT": "agent:chat-bili-me",
            "FAKE_CLI_LOG": str(log),
        }
        proc = subprocess.run(
            [str(self.home / "bin" / "bili"), "status"],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("refusing fallback", proc.stderr)
        self.assertFalse(log.exists())

    def test_bili_python_shim_uses_account_sandbox_and_sdk_credential(self) -> None:
        cfg.write_json(
            self.home / "states" / "plugins" / "bili" / "config.json",
            {"accounts": {"me": {"python": sys.executable}}},
        )
        cfg.write_json(
            self.home / "states" / "plugins" / "bili" / "accounts" / "me.json",
            {
                "SESSDATA": "sess-1",
                "biliJct": "csrf-1",
                "acTimeValue": "ac-1",
                "buvid3": "bv-3",
                "buvid4": "bv-4",
                "DedeUserID": "999",
            },
        )
        cfg.write_json(
            self.home / "states" / "chat-bili-me" / "record.json",
            {"id": "chat-bili-me", "kind": "chat", "channel": "bili", "account": "me"},
        )
        sdk_root = self.root / "fake-sdk"
        package = sdk_root / "bilibili_api"
        utils = package / "utils"
        utils.mkdir(parents=True)
        package.joinpath("__init__.py").write_text("", encoding="utf-8")
        utils.joinpath("__init__.py").write_text("", encoding="utf-8")
        utils.joinpath("network.py").write_text(
            "class Credential:\n"
            "    def __init__(self, sessdata=None, bili_jct=None, buvid3=None, buvid4=None, dedeuserid=None, ac_time_value=None, **kwargs):\n"
            "        self.sessdata = sessdata\n"
            "        self.bili_jct = bili_jct\n"
            "        self.buvid3 = buvid3\n"
            "        self.buvid4 = buvid4\n"
            "        self.dedeuserid = dedeuserid\n"
            "        self.ac_time_value = ac_time_value\n",
            encoding="utf-8",
        )
        script = (
            "import json, os\n"
            "from bili_auth import credential\n"
            "cred = credential()\n"
            "print(json.dumps({\n"
            "    'home': os.environ.get('HOME'),\n"
            "    'credential_file': os.environ.get('BILI_CREDENTIAL_FILE'),\n"
            "    'sessdata': cred.sessdata,\n"
            "    'bili_jct': cred.bili_jct,\n"
            "    'buvid3': cred.buvid3,\n"
            "    'buvid4': cred.buvid4,\n"
            "    'dedeuserid': cred.dedeuserid,\n"
            "    'ac_time_value': cred.ac_time_value,\n"
            "}))\n"
        )
        env = {
            "PATH": os.pathsep.join([str(self.home / "bin"), os.environ.get("PATH", "")]),
            "HOME": str(self.root / "global-home"),
            "MULTI_FREEHAND_HOME": str(self.home),
            "MULTI_FREEHAND_AGENT": "agent:chat-bili-me",
            "PYTHONPATH": str(sdk_root),
        }
        proc = subprocess.run(
            [str(self.home / "bin" / "bili-python"), "-c", script],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        result = json.loads(proc.stdout)
        sandbox_home = (self.home / "states" / "plugins" / "bili" / "cli-home" / "me").resolve()
        self.assertEqual(result["home"], str(sandbox_home))
        self.assertEqual(
            result["credential_file"],
            str(sandbox_home / ".bilibili-cli" / "credential.json"),
        )
        self.assertEqual(result["sessdata"], "sess-1")
        self.assertEqual(result["bili_jct"], "csrf-1")
        self.assertEqual(result["buvid3"], "bv-3")
        self.assertEqual(result["buvid4"], "bv-4")
        self.assertEqual(result["dedeuserid"], "999")
        self.assertEqual(result["ac_time_value"], "ac-1")

    def test_bili_python_shim_refuses_missing_credential_and_non_bili_agent(self) -> None:
        cfg.write_json(
            self.home / "states" / "plugins" / "bili" / "config.json",
            {"accounts": {"me": {"python": sys.executable}}},
        )
        cfg.write_json(
            self.home / "states" / "chat-bili-me" / "record.json",
            {"id": "chat-bili-me", "kind": "chat", "channel": "bili", "account": "me"},
        )
        env = {
            "PATH": os.pathsep.join([str(self.home / "bin"), os.environ.get("PATH", "")]),
            "HOME": str(self.root / "global-home"),
            "MULTI_FREEHAND_HOME": str(self.home),
            "MULTI_FREEHAND_AGENT": "agent:chat-bili-me",
        }
        proc = subprocess.run(
            [str(self.home / "bin" / "bili-python"), "-c", "print('should not run')"],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("refusing fallback", proc.stderr)
        self.assertEqual(proc.stdout, "")

        cfg.write_json(
            self.home / "states" / "chat-local-x" / "record.json",
            {"id": "chat-local-x", "kind": "chat", "channel": "local", "account": "alice"},
        )
        proc = subprocess.run(
            [str(self.home / "bin" / "bili-python"), "-c", "print('should not run')"],
            env={**env, "MULTI_FREEHAND_AGENT": "agent:chat-local-x"},
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("only available", proc.stderr)
        self.assertEqual(proc.stdout, "")

    def test_bili_shim_non_bili_agent_runs_global_cli(self) -> None:
        fake = self._fake_cli("bili")
        cfg.write_json(
            self.home / "states" / "chat-local-x" / "record.json",
            {"id": "chat-local-x", "kind": "chat", "channel": "local", "account": "alice"},
        )
        env = {
            "PATH": os.pathsep.join(
                [str(self.home / "bin"), str(fake.parent), os.environ.get("PATH", "")]
            ),
            "HOME": str(self.root / "global-home"),
            "MULTI_FREEHAND_HOME": str(self.home),
            "MULTI_FREEHAND_AGENT": "agent:chat-local-x",
            "FAKE_CLI_ECHO_CRED": "1",
        }
        proc = subprocess.run(
            [str(self.home / "bin" / "bili"), "--version"],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        result = json.loads(proc.stdout)
        self.assertEqual(result["home"], str(self.root / "global-home"))
        self.assertIsNone(result["cred"])

    def test_lark_shim_does_not_recurse_into_itself(self) -> None:
        fake = self._fake_cli("lark-cli")
        cfg.write_json(
            self.home / "states" / "plugins" / "lark" / "config.json",
            {"accounts": {"default": {"cli": ["lark-cli"]}}},
        )
        cfg.write_json(
            self.home / "states" / "plugins" / "lark" / "accounts" / "default.json",
            {"appId": "cli_default", "appSecret": "secret-default"},
        )
        cfg.write_json(
            self.home / "states" / "chat-lark-default" / "record.json",
            {"id": "chat-lark-default", "kind": "chat", "channel": "lark", "account": "default"},
        )
        log = self.root / "lark-calls.jsonl"
        env = {
            "PATH": os.pathsep.join([str(self.home / "bin"), str(fake.parent), os.environ.get("PATH", "")]),
            "HOME": str(self.root / "global-home"),
            "MULTI_FREEHAND_HOME": str(self.home),
            "MULTI_FREEHAND_AGENT": "agent:chat-lark-default",
            "FAKE_CLI_LOG": str(log),
        }
        proc = subprocess.run(
            [str(self.home / "bin" / "lark-cli"), "im", "+messages-send", "--chat-id", "oc_1", "--text", "hi"],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        calls = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["argv"], ["im", "+messages-send", "--chat-id", "oc_1", "--text", "hi"])
        store = self.home.resolve() / "states" / "plugins" / "lark" / "cli" / "default"
        self.assertEqual(Path(calls[0]["home"]).resolve(), store / "home")
        self.assertEqual(Path(calls[0]["lark_config_dir"]).resolve(), store / "config")
        self.assertEqual(calls[0]["lark_channel"], "1")
        self.assertIsNone(calls[0]["lark_app_id"])
        self.assertIsNone(calls[0]["lark_app_secret"])
        self.assertTrue((store / "config" / "lark-channel" / "config.json").is_file())

    def test_lark_send_cli_parses_nested_message_id_and_failure(self) -> None:
        fake = self._fake_cli("lark-cli")
        cfg.write_json(
            self.home / "states" / "plugins" / "lark" / "config.json",
            {"accounts": {"default": {"cli": [str(fake)]}}},
        )
        cfg.write_json(
            self.home / "states" / "plugins" / "lark" / "accounts" / "default.json",
            {"appId": "cli_default", "appSecret": "secret-default"},
        )
        log = self.root / "lark-cli.log"
        old = os.environ.get("FAKE_CLI_LOG")
        os.environ["FAKE_CLI_LOG"] = str(log)
        self.addCleanup(
            lambda: os.environ.pop("FAKE_CLI_LOG", None)
            if old is None
            else os.environ.__setitem__("FAKE_CLI_LOG", old)
        )
        output = plugins.run_cli(
            self.home,
            "lark",
            [
                "send",
                json.dumps({"account": "default", "target": "channel:lark:default:oc_chat", "text": "hello"}),
            ],
        )
        receipt = json.loads(output)
        self.assertTrue(receipt["sent"])
        self.assertEqual(receipt["messageId"], "om_123")
        calls = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(calls), 1)
        self.assertEqual(
            calls[0]["argv"],
            ["im", "+messages-send", "--as", "bot", "--chat-id", "oc_chat", "--text", "hello"],
        )
        store = self.home.resolve() / "states" / "plugins" / "lark" / "cli" / "default"
        self.assertEqual(Path(calls[0]["home"]).resolve(), store / "home")
        self.assertEqual(Path(calls[0]["lark_config_dir"]).resolve(), store / "config")
        self.assertTrue((store / "config" / "lark-channel" / "config.json").is_file())
        self.assertIsNone(calls[0]["lark_app_id"])
        self.assertIsNone(calls[0]["lark_app_secret"])

        os.environ["FAKE_CLI_MODE"] = "fail"
        self.addCleanup(lambda: os.environ.pop("FAKE_CLI_MODE", None))
        output = plugins.run_cli(
            self.home,
            "lark",
            [
                "send",
                json.dumps({"account": "default", "target": "channel:lark:default:oc_chat", "text": "hello"}),
            ],
        )
        failed = json.loads(output)
        self.assertFalse(failed["sent"])
        self.assertEqual(failed["exit_code"], 3)
        self.assertIn("boom", failed["error"])

    def test_lark_send_supports_rich_message_payloads(self) -> None:
        fake = self._fake_cli("lark-cli")
        cfg.write_json(
            self.home / "states" / "plugins" / "lark" / "config.json",
            {"accounts": {"default": {"cli": [str(fake)]}}},
        )
        cfg.write_json(
            self.home / "states" / "plugins" / "lark" / "accounts" / "default.json",
            {"appId": "cli_default", "appSecret": "secret-default"},
        )
        log = self.root / "lark-rich-cli.log"
        old = os.environ.get("FAKE_CLI_LOG")
        os.environ["FAKE_CLI_LOG"] = str(log)
        self.addCleanup(
            lambda: os.environ.pop("FAKE_CLI_LOG", None)
            if old is None
            else os.environ.__setitem__("FAKE_CLI_LOG", old)
        )
        cases = [
            ({"markdown": "**hi**"}, ["--markdown", "**hi**"]),
            ({"image": "https://example.invalid/a.png"}, ["--image", "https://example.invalid/a.png"]),
            ({"file": "file_key"}, ["--file", "file_key"]),
            (
                {"video": "https://example.invalid/v.mp4", "videoCover": "cover_key"},
                ["--video", "https://example.invalid/v.mp4", "--video-cover", "cover_key"],
            ),
            ({"audio": "audio_key"}, ["--audio", "audio_key"]),
            (
                {"content": {"tag": "div"}, "msgType": "interactive"},
                ["--content", '{"tag":"div"}', "--msg-type", "interactive"],
            ),
        ]
        for payload, expected_args in cases:
            output = plugins.run_cli(
                self.home,
                "lark",
                [
                    "send",
                    json.dumps(
                        {
                            "account": "default",
                            "target": "channel:lark:default:oc_chat",
                            **payload,
                        }
                    ),
                ],
            )
            self.assertTrue(json.loads(output)["sent"])
            calls = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(
                calls[-1]["argv"],
                ["im", "+messages-send", "--as", "bot", "--chat-id", "oc_chat", *expected_args],
            )
        output = plugins.run_cli(
            self.home,
            "lark",
            [
                "send",
                json.dumps(
                    {
                        "account": "default",
                        "target": "channel:lark:default:oc_chat",
                        "text": "hi",
                        "image": "https://example.invalid/a.png",
                    }
                ),
            ],
        )
        multi = json.loads(output)
        self.assertTrue(multi["sent"])
        self.assertEqual(len(multi["messageIds"]), 2)
        self.assertEqual(len(multi["parts"]), 2)
        calls = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(
            [call["argv"][-2:] for call in calls[-2:]],
            [["--text", "hi"], ["--image", "https://example.invalid/a.png"]],
        )
        with self.assertRaisesRegex(plugin_registry.PluginError, "at least one content field"):
            plugins.run_cli(
                self.home,
                "lark",
                [
                    "send",
                    json.dumps(
                        {
                            "account": "default",
                            "target": "channel:lark:default:oc_chat",
                        }
                    ),
                ],
            )

    def test_worker_entry_rejects_invalid_account_and_skips_receive_when_listen_false(self) -> None:
        env = dict(os.environ)
        env["MULTI_FREEHAND_HOME"] = str(self.home)
        cfg.write_json(
            self.home / "states" / "plugins" / "qq" / "config.json",
            {"accounts": {"default": {"listen": False}}},
        )
        # runtime 按进程组停止渠道 worker。
        proc = subprocess.Popen(
            [sys.executable, "-m", "multi_freehand", "plugin", "qq", "worker", '{"account":"default"}'],
            cwd=str(REPO),
            env={
                **env,
                "PYTHONPATH": str(REPO),
                "MULTI_FREEHAND_URL": "http://127.0.0.1:9",
            },
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            time.sleep(0.4)
            self.assertIsNone(proc.poll(), "worker should stay alive while waiting for send jobs")
        finally:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            proc.wait(timeout=5)
        deadline = time.time() + 3
        while time.time() < deadline:
            try:
                os.killpg(proc.pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        else:
            self.fail("channel worker process group did not exit after SIGTERM")
        bad = subprocess.run(
            [sys.executable, "-m", "multi_freehand", "plugin", "qq", "worker", '{"account":"../bad"}'],
            cwd=str(REPO),
            env={**env, "PYTHONPATH": str(REPO)},
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn("Invalid account", bad.stderr)


def install_probe(home):
    folder = home / "plugins/channel/probe"
    cfg.write_json(folder / "plugin.json", {"kind": "external", "cli": ["python3", "worker.py"],
                                            "storage": "../../_shared/storage.py"})
    (folder / "worker.py").write_text("import signal\nsignal.pause()\n".replace("\n", "\n"))


class ServiceLifecycleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        cfg.ensure_layout(self.home)
        plugins.install_bin_shims(self.home)
        for plugin in plugin_registry.list_plugins(self.home):
            if plugin["dependencies"]:
                plugin_registry.set_plugin_enabled(self.home, plugin["id"], False)
        install_probe(self.home)
        cfg.write_json(
            self.home / "states" / "plugins" / "probe" / "config.json",
            {"accounts": {"alice": {"title": "Local:alice"}}},
        )

    def _free_port(self) -> int:
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        return port

    def _channels(self) -> dict:
        path = self.home / "runtime" / "channels.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}

    @staticmethod
    def _alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False

    def _wait(self, predicate, timeout: float = 8.0, message: str = "condition not met") -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if predicate():
                return
            time.sleep(0.05)
        self.fail(message)

    def _env(self) -> tuple[dict[str, str], int, int]:
        core_port = self._free_port()
        web_port = self._free_port()
        return (
            {
                **os.environ,
                "PYTHONPATH": str(REPO),
            },
            core_port,
            web_port,
        )

    @staticmethod
    def _request_json(url: str, method: str = "GET", payload: dict | None = None):
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {"content-type": "application/json"} if data is not None else {}
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        with urllib.request.urlopen(request, timeout=15) as response:
            return json.loads(response.read().decode("utf-8") or "{}")

    def _runtime_pid(self, core_port: int) -> int | None:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{core_port}/health", timeout=0.5) as response:
                data = json.loads(response.read().decode("utf-8") or "{}")
        except Exception:  # noqa: BLE001
            return None
        pid = data.get("pid") if isinstance(data, dict) else None
        return pid if isinstance(pid, int) and not isinstance(pid, bool) else None

    def _web_ready(self, web_port: int) -> bool:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{web_port}/healthz", timeout=0.5) as response:
                data = json.loads(response.read().decode("utf-8") or "{}")
        except Exception:  # noqa: BLE001
            return False
        return data.get("home") == str(self.home.resolve())

    def _instance_state(self, web_port: int) -> str:
        return self._request_json(f"http://127.0.0.1:{web_port}/api/workbench")["instance"]["state"]

    def test_sidebar_toggle_stops_runtime_but_keeps_web_and_runtime_exit_kills_workers(self) -> None:
        env, core_port, web_port = self._env()
        process = subprocess.Popen(
            [sys.executable, "-m", "multi_freehand", "--home", str(self.home), "web", "--runtime-port", str(core_port), "--port", str(web_port)],
            cwd=str(REPO),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        pids: set[int] = set()
        try:
            self._wait(lambda: self._web_ready(web_port), message="web did not start")
            base = f"http://127.0.0.1:{web_port}"
            self.assertEqual(self._instance_state(web_port), "stopped")
            self.assertEqual(self._channels(), {})
            started = self._request_json(base + "/api/instance/start", "POST", {})
            self.assertEqual(started["state"], "running")
            self._wait(
                lambda: "probe-alice" in self._channels(),
                message="probe worker was not started",
            )
            first = self._channels()["probe-alice"]["pid"]
            pids.add(first)
            self.assertTrue(self._alive(first))
            self.assertEqual(self._instance_state(web_port), "running")
            self.assertTrue(self._request_json(base + "/healthz")["ok"])

            os.killpg(first, signal.SIGKILL)
            self._wait(
                lambda: "probe-alice" in self._channels()
                and self._channels()["probe-alice"].get("pid") != first
                and self._alive(self._channels()["probe-alice"]["pid"]),
                message="missing channel worker was not restarted",
            )
            second = self._channels()["probe-alice"]["pid"]
            pids.add(second)

            manifest = self.home / "plugins" / "channel" / "probe" / "plugin.json"
            original = json.loads(manifest.read_text(encoding="utf-8"))
            manifest.write_text(json.dumps({**original, "enabled": False}), encoding="utf-8")
            self._wait(
                lambda: "probe-alice" not in self._channels() and not self._alive(second),
                message="channel worker was not stopped when its plugin was disabled",
            )

            manifest.write_text(json.dumps(original), encoding="utf-8")
            self._wait(
                lambda: "probe-alice" in self._channels()
                and self._alive(self._channels()["probe-alice"]["pid"]),
                message="channel worker was not started when its plugin was enabled",
            )
            third = self._channels()["probe-alice"]["pid"]
            pids.add(third)

            stopped = self._request_json(base + "/api/instance/stop", "POST", {})
            self.assertEqual(stopped["state"], "stopped")
            self._wait(
                lambda: "probe-alice" not in self._channels() and not self._alive(third),
                message="channel worker was not stopped with runtime",
            )
            self.assertEqual(self._channels(), {})
            self.assertTrue(self._request_json(base + "/healthz")["ok"])
            self.assertEqual(self._instance_state(web_port), "stopped")
            self.assertIn("chat", self._request_json(base + "/api/workbench"))
            with self.assertRaises(urllib.error.HTTPError) as failure:
                self._request_json(base + "/api/chat", "POST", {"text": "hello"})
            self.assertIn("runtime is not running", failure.exception.read().decode("utf-8"))

            started = self._request_json(base + "/api/instance/start", "POST", {})
            self.assertEqual(started["state"], "running")
            self._wait(
                lambda: "probe-alice" in self._channels()
                and self._alive(self._channels()["probe-alice"]["pid"]),
                message="channel worker was not restarted with runtime",
            )
            fourth = self._channels()["probe-alice"]["pid"]
            pids.add(fourth)

            runtime_pid = self._runtime_pid(core_port)
            self.assertIsNotNone(runtime_pid)
            os.kill(runtime_pid, signal.SIGTERM)
            self._wait(lambda: not self._alive(fourth) and self._channels() == {},
                       message="runtime did not finish channel worker cleanup")
            self.assertTrue(self._request_json(base + "/healthz")["ok"])
            self._wait(
                lambda: self._instance_state(web_port) == "stopped",
                message="web did not notice runtime exit",
            )
        finally:
            if process.poll() is None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except OSError:
                    pass
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
            runtime_pid = self._runtime_pid(core_port)
            if runtime_pid is not None:
                try:
                    os.killpg(runtime_pid, signal.SIGKILL)
                except OSError:
                    pass
            for pid in pids:
                try:
                    os.killpg(pid, signal.SIGKILL)
                except OSError:
                    pass

    def test_web_exit_reclaims_owned_runtime_and_worker(self) -> None:
        for sig in (signal.SIGTERM, signal.SIGKILL):
            with self.subTest(sig=sig):
                env, core, port = self._env()
                base = f"http://127.0.0.1:{port}"
                web = subprocess.Popen(
                    [sys.executable, "-m", "multi_freehand", "--home", str(self.home),
                     "web", "--port", str(port), "--runtime-port", str(core)],
                    cwd=REPO, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                try:
                    self._wait(lambda: self._web_ready(port))
                    self._request_json(base + "/api/instance/start", "POST", {})
                    self._wait(lambda: "probe-alice" in self._channels())
                    pid = self._runtime_pid(core)
                    worker = self._channels()["probe-alice"]["pid"]
                    web.send_signal(sig)
                    web.wait(timeout=15)
                    self._wait(lambda: not self._alive(pid) and not self._alive(worker),
                               message="owned runtime or worker survived Web")
                finally:
                    if web.poll() is None:
                        web.terminate()
                        web.wait(timeout=15)
                    from multi_freehand.runtime.instance import RuntimeController
                    RuntimeController(self.home, core).stop()

    def test_runtime_start_does_not_start_web_and_web_reuses_running_runtime(self) -> None:
        env, core_port, web_port = self._env()
        runtime = subprocess.Popen(
            [sys.executable, "-m", "multi_freehand", "--home", str(self.home), "serve", "--port", str(core_port)],
            cwd=str(REPO),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        web: subprocess.Popen | None = None
        pids: set[int] = set()
        try:
            self._wait(lambda: "probe-alice" in self._channels(), message="runtime did not start channel worker")
            first = self._channels()["probe-alice"]["pid"]
            pids.add(first)
            self._wait(lambda: self._runtime_pid(core_port) == runtime.pid, message="runtime health did not come up")
            with self.assertRaises(Exception):
                urllib.request.urlopen(f"http://127.0.0.1:{web_port}/healthz", timeout=0.5)

            web = subprocess.Popen(
                [sys.executable, "-m", "multi_freehand", "--home", str(self.home), "web", "--runtime-port", str(core_port), "--port", str(web_port)],
                cwd=str(REPO),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            self._wait(lambda: self._web_ready(web_port), message="web did not start")
            self.assertEqual(self._instance_state(web_port), "running")
            self.assertEqual(self._runtime_pid(core_port), runtime.pid)
            self.assertEqual(self._channels()["probe-alice"]["pid"], first)

            os.killpg(web.pid, signal.SIGTERM)
            web.wait(timeout=10)
            self.assertEqual(self._runtime_pid(core_port), runtime.pid)
            self.assertTrue(self._alive(first))

            os.killpg(runtime.pid, signal.SIGTERM)
            runtime.wait(timeout=10)
            self._wait(lambda: not self._alive(first), message="channel worker survived runtime exit")
            self.assertEqual(self._channels(), {})
        finally:
            if web is not None and web.poll() is None:
                try:
                    os.killpg(web.pid, signal.SIGKILL)
                except OSError:
                    pass
                try:
                    web.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
            if runtime.poll() is None:
                try:
                    os.killpg(runtime.pid, signal.SIGKILL)
                except OSError:
                    pass
                try:
                    runtime.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
            for pid in pids:
                try:
                    os.killpg(pid, signal.SIGKILL)
                except OSError:
                    pass

    def test_abox_status_and_stop_detached_instance(self) -> None:
        env, core, port = self._env()
        env.update(MULTI_FREEHAND_ABOX_PORT=str(core), MULTI_FREEHAND_ABOX_WEB_PORT=str(port))
        cmd = [sys.executable, str(REPO / "plugins/backend/abox/start.py")]
        def run(action, environ):
            return json.loads(subprocess.check_output([*cmd, action, str(self.root)],
                                                      env=environ, cwd=REPO, timeout=75))
        launched = run("start", env)
        worker = pid = None
        try:
            self.assertEqual(launched["runtimeState"], "running")
            self.assertFalse(self._web_ready(port))
            self.assertEqual(run("start", env)["pid"], launched["pid"])
            status = run("status", os.environ)
            self.assertEqual((status["pid"], status["runtimeState"]), (launched["pid"], "running"))
            self._wait(lambda: "probe-alice" in self._channels())
            worker = self._channels()["probe-alice"]["pid"]
            pid = self._runtime_pid(core)
        finally:
            run("stop", os.environ)
        self._wait(lambda: all(not self._alive(p) for p in (launched["pid"], worker, pid) if p))
        self.assertEqual(run("status", env)["runtimeState"], "stopped")
        self.assertEqual(run("stop", env)["state"], "stopped")


class CliServeSupervisionTests(unittest.TestCase):
    def test_empty_home_web_starts_stopped_and_starts_runtime_on_request(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, socket.socket() as control, socket.socket() as web:
            home = Path(tmp).resolve() / "empty"
            control.bind(("127.0.0.1", 0))
            web.bind(("127.0.0.1", 0))
            runtime_port, web_port = control.getsockname()[1], web.getsockname()[1]
            args = [sys.executable, "-m", "multi_freehand", "--home", str(home), "web",
                    "--runtime-port", str(runtime_port), "--port", str(web_port)]
            control.listen()
            web.close()
            # 用另一个服务模拟已被占用的 runtime 端口。
            import threading
            def respond():
                with control.accept()[0] as client:
                    client.recv(4096)
                    client.sendall(b'HTTP/1.0 200 OK\r\n\r\n{"ok":true,"home":"/another"}')
            thread = threading.Thread(target=respond, daemon=True)
            thread.start()
            conflict = subprocess.run(args, cwd=REPO, capture_output=True, text=True, timeout=10)
            self.assertNotEqual(conflict.returncode, 0)
            self.assertIn("does not serve runtime home", conflict.stderr)
            with self.assertRaises(ConnectionRefusedError):
                socket.create_connection(("127.0.0.1", web_port), timeout=1)
            thread.join(timeout=2)
            control.close()
            with subprocess.Popen(args, cwd=REPO, stdout=subprocess.PIPE, text=True) as proc:
                try:
                    url = f"http://127.0.0.1:{web_port}"
                    deadline = time.monotonic() + 10
                    while time.monotonic() < deadline:
                        self.assertIsNone(proc.poll())
                        try:
                            with urllib.request.urlopen(url + "/api/workbench", timeout=1) as response:
                                workbench = json.load(response)
                            break
                        except urllib.error.URLError:
                            time.sleep(0.05)
                    else:
                        self.fail("Web did not start")
                    self.assertEqual(workbench["instance"]["state"], "stopped")
                    self.assertTrue({"abox", "bili", "boss", "github", "lark", "qq", "tieba"}
                                    <= {p["id"] for p in workbench["plugins"]})
                    self.assertEqual(
                        {channel["id"] for channel in workbench["channels"]},
                        {"bili", "boss", "fanqie", "github", "lark", "qq", "tieba"},
                    )
                    self.assertTrue(all(channel["accounts"] == [] for channel in workbench["channels"]))
                    self.assertFalse((home / "plugins").exists())
                    request = urllib.request.Request(
                        url + "/api/instance/start",
                        data=b"{}",
                        headers={"content-type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(request, timeout=60) as response:
                        started = json.load(response)
                    self.assertEqual(started, {"available": True, "state": "running"})
                    with urllib.request.urlopen(url + "/api/workbench", timeout=1) as response:
                        self.assertEqual(json.load(response)["instance"]["state"], "running")
                finally:
                    from multi_freehand.runtime.instance import RuntimeController
                    proc.terminate()
                    proc.wait(timeout=5)
                    RuntimeController(home, runtime_port).stop()

    def test_serve_supervises_channel_workers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            cfg.ensure_layout(home)
            plugins.install_bin_shims(home)
            for plugin in plugin_registry.list_plugins(home):
                if plugin["dependencies"]:
                    plugin_registry.set_plugin_enabled(home, plugin["id"], False)
            install_probe(home)
            cfg.write_json(
                home / "states" / "plugins" / "probe" / "config.json",
                {"accounts": {"alice": {"title": "Local:alice"}}},
            )
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            env = {**os.environ, "PYTHONPATH": str(REPO), "MULTI_FREEHAND_HOME": str(home)}
            process = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "multi_freehand",
                    "--home",
                    str(home),
                    "serve",
                    "--port",
                    str(port),
                ],
                cwd=str(REPO),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            state_path = home / "runtime" / "channels.json"
            worker_pid: int | None = None
            try:
                def channels() -> dict:
                    try:
                        data = json.loads(state_path.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        return {}
                    return data if isinstance(data, dict) else {}

                def alive(pid: int) -> bool:
                    try:
                        os.kill(pid, 0)
                        return True
                    except OSError:
                        return False

                deadline = time.time() + 10.0
                while time.time() < deadline:
                    self.assertIsNone(process.poll(), f"serve exited with code {process.returncode}")
                    data = channels()
                    entry = data.get("probe-alice")
                    if isinstance(entry, dict) and isinstance(entry.get("pid"), int) and alive(entry["pid"]):
                        worker_pid = entry["pid"]
                        break
                    time.sleep(0.05)
                self.assertIsNotNone(worker_pid, "serve did not start channel worker")

                os.killpg(process.pid, signal.SIGTERM)
                self.assertEqual(process.wait(timeout=10), 0)
                deadline = time.time() + 5.0
                while time.time() < deadline and worker_pid is not None and alive(worker_pid):
                    time.sleep(0.05)
                self.assertFalse(alive(worker_pid), "channel worker survived serve exit")
                self.assertEqual(channels(), {})
            finally:
                if process.poll() is None:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except OSError:
                        pass
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        pass
                if worker_pid is not None:
                    try:
                        os.killpg(worker_pid, signal.SIGKILL)
                    except OSError:
                        pass


if __name__ == "__main__":
    unittest.main()
