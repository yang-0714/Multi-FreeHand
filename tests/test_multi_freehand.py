from __future__ import annotations

import gzip
import hashlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
import uuid
from unittest.mock import patch
from collections import defaultdict, deque
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from multi_freehand import cli  # noqa: E402
from multi_freehand.runtime import (  # noqa: E402
    agent as runtime_agent,
    calltrace,
    config as cfg,
    local_channel,
    messages,
    plugin_registry,
    plugins,
    prompts,
    providers,
    instance_api as viewer,
    viewertrace,
    worker as runtime_worker,
)
from multi_freehand.runtime.router import ModelUsageTracker, Router  # noqa: E402
from multi_freehand.runtime.viewer import start_viewer

SCRIPTS: dict[str, deque] = defaultdict(deque)
SCRIPTS_LOCK = threading.Lock()
CAPTURED: dict[str, list] = defaultdict(list)


def request_viewer_json(base: str, path: str, method: str = "GET", payload: dict | None = None):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(
        base + path,
        data=data,
        headers={"content-type": "application/json"} if data is not None else {},
        method=method,
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        return json.loads(response.read().decode("utf-8"))


def clear_scripts() -> None:
    with SCRIPTS_LOCK:
        SCRIPTS.clear()
        CAPTURED.clear()


def push_script(agent_id: str, *steps) -> None:
    with SCRIPTS_LOCK:
        SCRIPTS[agent_id].extend(steps)


def text_step(text: str) -> dict:
    return {
        "output": [
            {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": text}],
            }
        ],
        "usage": {"input_tokens": 10, "output_tokens": 2},
        "status": "completed",
    }


def capture_step(seen: list[str], text: str):
    def step(agent) -> dict:
        seen.append(json.dumps(agent.items, ensure_ascii=False))
        return text_step(text)

    return step


def tool_step(name: str, args: dict, text: str = "") -> dict:
    return multi_tool_step((name, args), text=text)


def multi_tool_step(*calls: tuple[str, dict], text: str = "") -> dict:
    output = []
    if text:
        output.append(
            {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": text}],
            }
        )
    for name, args in calls:
        output.append(
            {
                "type": "function_call",
                "call_id": f"call-{uuid.uuid4().hex[:8]}",
                "name": name,
                "arguments": json.dumps(args),
            }
        )
    return {"output": output, "usage": {"input_tokens": 10, "output_tokens": 2}, "status": "completed"}


class ScriptedAgent(runtime_agent.Agent):
    def __init__(self, root: Path, agent_id: str) -> None:
        super().__init__(root)
        self.script_agent_id = agent_id

    def call_model(self) -> dict:
        with SCRIPTS_LOCK:
            queue = SCRIPTS.get(self.script_agent_id)
            if not queue:
                raise AssertionError(f"no scripted model response left for {self.script_agent_id}")
            step = queue.popleft()
        if callable(step):
            return step(self)
        return step


def factory(root: Path, agent_id: str) -> ScriptedAgent:
    return ScriptedAgent(root, agent_id)


def transcript_text(home: Path, session_root: Path) -> str:
    path = cfg.transcript_path(home, session_root.parent.name)
    if not path.exists():
        return ""
    return path.read_text(encoding="utf-8")


def events_of(home: Path, agent_id: str) -> list[dict]:
    path = cfg.events_path(home, agent_id)
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


class MultiFreehandTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "home"
        cfg.ensure_layout(self.home)
        plugins.install_bundled(self.home)
        clear_scripts()
        self.router = Router(self.home, url="http://127.0.0.1:0", agent_factory=factory)
        self.addCleanup(self._cleanup)

    def _cleanup(self) -> None:
        self.router.close()
        self.tmp.cleanup()

    def start_channel_worker(self, plugin: str, account: str) -> subprocess.Popen:
        from multi_freehand.runtime.control import control_server

        control = getattr(self, "_test_control", None)
        if control is None:
            control = control_server(self.router, "127.0.0.1", 0, "test")
            self._test_control = control
            self._test_control_url = f"http://127.0.0.1:{control.server_address[1]}"
            threading.Thread(target=control.serve_forever, daemon=True).start()
            self.addCleanup(self._stop_test_control)
        workers = getattr(self, "_channel_workers", None)
        if workers is None:
            workers = {}
            self._channel_workers = workers
            self.addCleanup(self._stop_channel_workers)
        key = (plugin, account)
        proc = workers.get(key)
        if proc is not None and proc.poll() is None:
            return proc
        env = dict(os.environ)
        env["MULTI_FREEHAND_HOME"] = str(self.home)
        env["MULTI_FREEHAND_URL"] = self._test_control_url
        env["PYTHONPATH"] = str(REPO_ROOT) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        log = (self.home / f"worker-{plugin}-{account}.log").open("ab")
        try:
            proc = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "multi_freehand",
                    "plugin",
                    plugin,
                    "worker",
                    json.dumps({"account": account}),
                ],
                cwd=REPO_ROOT,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
                start_new_session=True,
            )
        finally:
            log.close()
        workers[key] = proc
        return proc

    def _stop_test_control(self) -> None:
        control = getattr(self, "_test_control", None)
        if control is not None:
            control.shutdown()
            control.server_close()
            self._test_control = None

    def _stop_channel_workers(self) -> None:
        for proc in getattr(self, "_channel_workers", {}).values():
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except OSError:
                pass
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    pass
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    pass

    def create_chat(self, channel: str = "local", account: str = "alice", title: str | None = None) -> dict:
        return self.router.create_chat(channel, account, title=title)

    def create_task(self, title: str = "Billing", description: str | None = None, actor: str | None = None) -> dict:
        if description is None:
            description = "Handle invoices."
        if actor is None:
            chats = [r for r in cfg.list_agent_records(self.home) if r.get("kind") == "chat"]
            chat = chats[0] if chats else self.create_chat("local", "task-creator", title="Task creator")
            actor = f"agent:{chat['id']}"
        return self.router.create_task(actor, title=title, description=description)

    def record_model_cost(self, root: Path, cost_usd: float | None, ts_s: float | None = None) -> None:
        log_dir = root / "log"
        log_dir.mkdir(parents=True, exist_ok=True)
        record = {
            "ts": time.time() if ts_s is None else float(ts_s),
            "turn": 1,
            "kind": "model_call",
            "cost_usd": cost_usd,
        }
        with open(log_dir / "journal.jsonl", "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record) + "\n")

    def wait(self, agent_id: str, timeout: float = 5.0) -> None:
        worker = self.router.worker_for(agent_id)
        self.assertTrue(worker.wait_idle(timeout), f"worker {agent_id} did not become idle")

    def wait_until(self, predicate, timeout: float = 8.0, message: str = "condition not met") -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if predicate():
                return
            time.sleep(0.02)
        self.fail(message)

    def record_local_reply(self, record):
        with patch("multi_freehand.runtime.local_channel.time.time", return_value=record["at"] / 1000):
            local_channel.deliver(self.home, {**record, "id": record["message"]["text"]})

    def wait_outbox(self, channel: str, count: int, timeout: float = 8.0) -> list[dict]:
        self.wait_until(
            lambda: len(local_channel.replies(self.home)) >= count,
            timeout=timeout,
            message=f"outbox for {channel} did not reach {count}",
        )
        return local_channel.replies(self.home)

    def wait_channel_idle(self, timeout: float = 8.0) -> None:
        def idle() -> bool:
            state_file = self.home / "runtime" / "pending-requests.json"
            if not state_file.exists():
                return True
            data = json.loads(state_file.read_text(encoding="utf-8"))
            return not any(
                item.get("kind") == "channel" and item.get("stage") in ("queued", "sending")
                for item in data.get("requests", [])
            )

        self.wait_until(idle, timeout=timeout, message="channel send queue did not drain")

    def pending_requests(self) -> list[dict]:
        path = self.home / "runtime" / "pending-requests.json"
        if not path.exists():
            return []
        data = json.loads(path.read_text(encoding="utf-8"))
        return data.get("requests", [])

    # ---- addresses / validation ------------------------------------------------------------------------------------ #
    def test_addresses_and_validation(self) -> None:
        self.assertEqual(
            messages.parse_address("channel:qq:123:peer-x"),
            {
                "kind": "channel",
                "channel": "qq",
                "account": "123",
                "peer": "peer-x",
                "address": "channel:qq:123:peer-x",
            },
        )
        self.assertEqual(messages.parse_address("agent:task-1")["id"], "task-1")
        self.assertEqual(messages.parse_address("plugin:persona")["id"], "persona")
        for bad in ("", "agent:", "channel:local", "channel:bad space:acct", "plugin:"):
            with self.assertRaises(ValueError):
                messages.parse_address(bad)
        self.create_chat("local", "alice")
        with self.assertRaisesRegex(ValueError, "description"):
            messages.validate_envelope(
                {"source": "agent:chat-local-alice", "target": "agent:chat-local-alice", "message": {"text": "hi"}}
            )
        with self.assertRaisesRegex(ValueError, "plugin address"):
            self.router.send(
                {
                    "source": "plugin:persona",
                    "target": "plugin:persona",
                    "description": "plugin target",
                }
            )
        with self.assertRaisesRegex(ValueError, "map"):
            messages.validate_envelope(
                {
                    "source": "channel:local:test-sender",
                    "target": "channel:local:test-sender",
                    "description": "bad message",
                    "message": "not-a-map",
                }
            )
        with self.assertRaisesRegex(ValueError, "delivery"):
            messages.validate_envelope(
                {
                    "source": "channel:local:test-sender",
                    "target": "channel:local:test-sender",
                    "description": "bad delivery",
                    "delivery": "later",
                }
            )
        self.assertEqual(
            messages.validate_envelope(
                {
                    "source": "channel:local:test-sender",
                    "target": "agent:chat-local-alice",
                    "description": "remind delivery",
                    "delivery": "remind",
                }
            ).get("delivery"),
            "remind",
        )
        self.assertIn(
            "description",
            runtime_agent.invalid_arguments(
                "message", {"source": "channel:local:test-sender", "target": "channel:local:test-sender"}
            )
            or "",
        )
        self.assertIn(
            "map",
            runtime_agent.invalid_arguments(
                "message",
                {
                    "source": "channel:local:test-sender",
                    "target": "channel:local:test-sender",
                    "description": "bad expect",
                    "expect": "x",
                },
            )
            or "",
        )
        for bad_delay in (0, -1, True, "5", float("inf"), float("nan")):
            with self.assertRaisesRegex(ValueError, "delay_s"):
                messages.validate_envelope(
                    {
                        "source": "channel:local:test-sender",
                        "target": "channel:local:test-sender",
                        "description": "bad delay",
                        "delay_s": bad_delay,
                    }
                )
        self.assertIn(
            "delay_s",
            runtime_agent.invalid_arguments(
                "message",
                {
                    "source": "channel:local:test-sender",
                    "target": "channel:local:test-sender",
                    "description": "bad delay",
                    "delay_s": 0,
                },
            )
            or "",
        )
        with self.assertRaisesRegex(ValueError, "unknown target agent"):
            self.router.send(
                {
                    "source": "agent:chat-local-alice",
                    "target": "agent:missing",
                    "description": "delayed to missing",
                    "delay_s": 1,
                }
            )
        self.assertFalse((self.home / "runtime" / "scheduled-messages.json").exists())
        self.assertIn(
            "timeout_s",
            runtime_agent.invalid_arguments(
                "message",
                {
                    "source": "channel:local:test-sender",
                    "target": "channel:local:alice",
                    "description": "bad timeout",
                    "timeout_s": 0,
                },
            )
            or "",
        )
        self.assertIsNone(
            runtime_agent.invalid_arguments(
                "message",
                {
                    "source": "channel:local:test-sender",
                    "target": "channel:local:alice",
                    "description": "ok",
                    "timeout_s": 5,
                    "message": {"text": "hi", "timeout_s": 99, "description": "payload"},
                },
            )
        )
        for bad_timeout in (0, -1, True, float("inf"), float("nan")):
            with self.assertRaisesRegex(ValueError, "timeout_s"):
                messages.validate_envelope(
                    {
                        "source": "channel:local:test-sender",
                        "target": "channel:local:test-sender",
                        "description": "bad timeout",
                        "timeout_s": bad_timeout,
                    }
                )
        raw = messages.validate_envelope(
            {
                "source": "channel:local:test-sender",
                "target": "channel:local:test-sender",
                "description": "pure maps",
                "timeout_s": 3,
                "message": {"text": "hi", "timeout_s": 1, "description": "kept"},
                "expect": {"nested": "value", "timeout_s": 2, "description": "kept too"},
            }
        )
        self.assertEqual(raw["description"], "pure maps")
        self.assertEqual(raw["timeout_s"], 3.0)
        self.assertEqual(
            raw["message"], {"text": "hi", "timeout_s": 1, "description": "kept"}
        )
        self.assertEqual(
            raw["expect"],
            {"nested": "value", "timeout_s": 2, "description": "kept too"},
        )
        with self.assertRaisesRegex(ValueError, "flat single-level"):
            messages.validate_envelope(
                {
                    "source": "channel:local:test-sender",
                    "target": "channel:local:test-sender",
                    "description": "nested expect",
                    "expect": {"nested": {"want": 1}},
                }
            )
        self.assertTrue(messages.message_matches_expect({"a": 1}, {"a": 1, "d": 3}))
        self.assertFalse(messages.message_matches_expect({"a": 1}, {"a": 2}))
        self.assertFalse(messages.message_matches_expect({"a": [1, 2]}, {"a": [1, 2, 3]}))
        self.assertTrue(messages.message_matches_expect({}, {"text": "anything"}))
        self.assertTrue(messages.message_matches_expect(None, "anything"))
        with self.assertRaisesRegex(ValueError, "command"):
            self.router.send(
                {
                    "source": "channel:local:test-sender",
                    "target": "channel:local:alice",
                    "description": "bad channel command",
                    "message": {"command": "true"},
                }
            )
        with self.assertRaisesRegex(ValueError, "non-empty map"):
            self.router.send(
                {
                    "source": "channel:local:test-sender",
                    "target": "channel:local:alice",
                    "description": "empty channel message",
                    "message": {},
                }
            )
        with self.assertRaisesRegex(ValueError, "expect"):
            self.router.send(
                {
                    "source": "channel:local:test-sender",
                    "target": "channel:local:alice",
                    "description": "bad channel expect",
                    "message": {"text": "hi"},
                    "expect": {"want": "x"},
                }
            )
        queued_expect = self.router.send(
            {
                "source": "channel:local:test-sender",
                "target": "channel:local:alice:bob",
                "description": "empty channel expect",
                "message": {"text": "hi"},
                "expect": {},
            }
        )
        self.assertTrue(queued_expect.get("queued"))
        self.assertIsNone(self.router.channel_take_ready("local", "alice"))
        self.assertEqual(local_channel.replies(self.home)[-1]["message"]["text"], "hi")
        with self.assertRaisesRegex(ValueError, "source"):
            self.router.send(
                {
                    "source": "agent:chat-local-alice",
                    "target": "agent:chat-local-alice",
                    "description": "wrong source",
                },
                caller="agent:other",
            )
        with self.assertRaisesRegex(ValueError, "unknown target"):
            self.router.send(
                {
                    "source": "agent:chat-local-alice",
                    "target": "agent:nobody",
                    "description": "missing agent",
                }
            )

    def test_nested_plugin_is_installed_and_discovered_by_the_same_rules(self) -> None:
        bundle = self.home / "bundle"
        nested = bundle / "external" / "team" / "sample"
        nested.mkdir(parents=True)
        cfg.write_json(nested / "plugin.json", {"kind": "external", "cli": ["python3", "cli.py"]})
        (nested / "cli.py").write_text("print('installed')", encoding="utf-8")
        with patch.object(plugins, "BUNDLED_PLUGINS_ROOT", bundle):
            plugins.install_bundled(self.home)
        self.assertEqual(plugin_registry.get_plugin(self.home, "sample")["relative"], "external/team/sample")
        self.assertEqual(plugins.run_cli(self.home, "sample", []).strip(), "installed")

    # ---- chat titles ----------------------------------------------------------------------------------------------- #
    def test_default_chat_title_format(self) -> None:
        with patch.object(plugins, "account_info", return_value=None):
            self.assertEqual(self.create_chat("local", "default")["title"], "Local:default")
            self.assertEqual(self.create_chat("local", "alice")["title"], "local:alice")
            self.assertEqual(self.create_chat("lark", "default")["title"], "飞书:default")
            cfg.write_json(
                self.home / "plugins" / "external" / "qq" / "state" / "config.json",
                {"accounts": {"1001": {"title": "QQ · 小鱼"}, "1002": {"title": "chat QQ:小鱼"}}},
            )
            self.assertEqual(self.create_chat("qq", "1001")["title"], "QQ · 小鱼")
            self.assertEqual(self.create_chat("qq", "1002")["title"], "chat QQ:小鱼")
            self.assertEqual(self.create_chat("qq", "1003")["title"], "QQ:1003")
            self.assertEqual(cfg.agent_title({"id": "c", "kind": "chat", "title": "chat 飞书:旧"}), "chat 飞书:旧")

    def test_chat_creation_initializes_account_info_from_plugin(self) -> None:
        plugin_dir = self.home / "plugins" / "external" / "profile"
        plugin_dir.mkdir(parents=True)
        (plugin_dir / "plugin.json").write_text(
            json.dumps(
                {
                    "kind": "external",
                    "storage": "../../_shared/storage.py",
                    "description": "Profile channel plugin.",
                    "cli": ["python3", "cli.py"],
                    "account": ["python3", "cli.py", "_account"],
                }
            ),
            encoding="utf-8",
        )
        (plugin_dir / "cli.py").write_text(
            "import json, os, sys\n"
            "from pathlib import Path\n"
            "args = json.loads(sys.stdin.read() or '{}')\n"
            "home = Path(os.environ['MULTI_FREEHAND_HOME'])\n"
            "with open(home / 'account_calls.jsonl', 'a', encoding='utf-8') as f:\n"
            "    f.write(json.dumps(args, ensure_ascii=False) + '\\n')\n"
            "if args.get('account') == 'fail':\n"
            "    raise SystemExit(1)\n"
            "print(json.dumps({'name': 'Real Account', 'title': 'Profile:Real Account'}, ensure_ascii=False))\n",
            encoding="utf-8",
        )
        (plugin_dir / "config.schema.json").write_text(
            json.dumps(
                {
                    "default": {
                        "accounts": {
                            "default": {"title": "chat profile:default"},
                            "custom": {"title": "chat profile:default"},
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        cfg.write_json(
            self.home / "plugins" / "external" / "profile" / "state" / "config.json",
            {
                "accounts": {
                    "default": {"title": "chat profile:default"},
                    "custom": {"title": "Custom Title"},
                }
            },
        )
        chat = self.create_chat("profile", "acct", title="Fallback title")
        self.assertEqual(chat["title"], "Profile:Real Account")
        calls = [
            json.loads(line)
            for line in (self.home / "account_calls.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.assertEqual(calls[-1], {"channel": "profile", "account": "acct"})
        failed = self.create_chat("profile", "fail", title="Fallback title")
        self.assertEqual(failed["title"], "Fallback title")
        default_title = self.create_chat("profile", "default")
        self.assertEqual(default_title["title"], "Profile:Real Account")
        calls = [
            json.loads(line)
            for line in (self.home / "account_calls.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        custom = self.create_chat("profile", "custom")
        self.assertEqual(custom["title"], "Custom Title")
        after = [
            json.loads(line)
            for line in (self.home / "account_calls.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.assertEqual(len(after), len(calls))
        for name in ("lark", "qq", "bili"):
            self.assertEqual(
                plugin_registry.get_plugin(self.home, name)["account"],
                ["python3", "cli.py", "_account"],
            )

    # ---- prompts --------------------------------------------------------------------------------------------------- #
    def test_global_system_prompt_and_turn_prefixes(self) -> None:
        alice = self.create_chat("local", "alice", title="Local assistant")
        qq = self.create_chat("qq", "1001", title="QQ sales")
        task = self.create_task("Billing", "Handle invoices.")
        system = prompts.system_prompt(self.home)
        self.assertIn("You run inside a minimal framework", system)
        self.assertIn("Your tools and their fields and usage are described in the tool definitions.", system)
        self.assertIn(
            "A turn ends when you reply without calling any tool; that reply is not automatically sent to any channel.",
            system,
        )
        self.assertNotIn("All agents have `bash` and `message`", system)
        self.assertNotIn("Chat agents also have the `fork` tool", system)
        self.assertIn("At the start of every turn a developer message is inserted", system)
        tools_pos = system.index("Your tools and their fields and usage are described in the tool definitions.")
        turn_pos = system.index("At the start of every turn a developer message is inserted")
        turn_end_pos = system.index("A turn ends when you reply without calling any tool")
        self.assertNotIn("Do not send acknowledgement-only messages.", system)
        self.assertNotIn("Message another agent only when you have a concrete result", system)
        home_pos = system.index(f"Your home is `{self.home}`.")
        self.assertTrue(tools_pos < turn_pos < turn_end_pos < home_pos)
        self.assertIn("- Runtime and plugin state: `states/<agent-id>/`.", system)
        self.assertNotIn("For a Chat, raw inbound messages", system)
        self.assertNotIn("states/<agent-id>/<channel>/messages.jsonl", system)
        self.assertIn("- Editable files: `agents/<agent-id>/`:", system)
        self.assertIn(
            "  - `transcript.json`: editable context, rewritten each turn; your edits are sent next",
            system,
        )
        self.assertIn(
            "  - `AGENT.md`: durable notes, reread each turn and appended to your turn prefix when non-empty",
            system,
        )
        self.assertIn("  - `skills/<skill-name>/SKILL.md`: reusable procedures", system)
        self.assertTrue(
            system.index("  - `transcript.json`")
            < system.index("  - `AGENT.md`")
            < system.index("  - `skills/<skill-name>/SKILL.md`")
        )
        self.assertNotIn("<agents-dir>", system)
        self.assertNotIn("stable user/channel preferences and tone", system)
        self.assertNotIn("curated list of other agents' skills relevant to your work", system)
        self.assertNotIn("move the details into a skill's `SKILL.md`", system)
        self.assertNotIn("add only a short trigger and pointer to your relevant-skills list", system)
        self.assertNotIn("Edit `AGENT.md` whenever this changes", system)
        self.assertNotIn("unnecessary or outdated content hurts cost and prompt caching", system)
        self.assertNotIn("{home}", system)
        self.assertNotIn("{skills_dir}", prompts.FIXED_PROMPT)
        self.assertNotIn("You are Chat bound", prompts.FIXED_PROMPT)
        self.assertNotIn("You are Chat bound", prompts.CHAT_ROLE)
        self.assertNotIn("task root", system)
        self.assertNotIn("task root", prompts.CHAT_ROLE)
        self.assertNotIn("## Other Chats", system)
        plugins_part = system.split("## Plugins", 1)[1].split("## MCP servers", 1)[0]
        self.assertTrue(plugins_part.startswith("\n\n### "))
        self.assertNotIn("Plugins can be modified at runtime; changes take effect without restarting.", system)
        self.assertNotIn("### local", plugins_part)
        self.assertNotIn("### qq", plugins_part)
        self.assertNotIn("### lark", plugins_part)
        self.assertNotIn(f"Path: {self.home / 'plugins' / 'external' / 'local'}", plugins_part)
        self.assertIn("### persona", plugins_part)
        self.assertIn(f"Path: {self.home / 'plugins' / 'internal' / 'persona'}", plugins_part)
        self.assertIn("CLI: `multi-freehand plugin persona --help`", plugins_part)
        self.assertNotIn("CLI by bash:", plugins_part)
        self.assertNotIn("CLI by Message:", plugins_part)
        self.assertNotIn("CLI by bash:", system)
        self.assertNotIn("You are Chat bound", plugins_part)
        self.assertNotIn("A turn ends when you reply without calling any tool", plugins_part)
        self.assertNotIn("{{channel}}", plugins_part)
        self.assertNotIn("{{account}}", plugins_part)
        self.assertNotIn("{{peer}}", plugins_part)
        self.assertNotIn("{{source}}", plugins_part)
        self.assertNotIn("Top-level message tool fields", system)
        self.assertNotIn("message.timeout_s", system)
        self.assertNotIn("expect.timeout_s", system)
        self.assertIn("CLI: `multi-freehand plugin persona --help`", system)
        self.assertNotIn("multi-freehand plugin local <operation>", system)
        self.assertNotIn("multi-freehand plugin persona <operation>", system)
        self.assertNotIn("multi-freehand channel outbox", system)
        self.assertNotIn("replaceable platform adapter", system)
        self.assertNotIn("`multi-freehand plugin qq --help`", system)
        self.assertNotIn("`multi-freehand plugin local --help`", system)
        lark = self.create_chat("lark", "default", title="Lark chat")
        for record in (alice, qq, lark, task):
            self.assertTrue(cfg.skill_dir(self.home, record["id"]).is_dir())
            self.assertTrue(cfg.agent_file(self.home, record["id"]).exists())
        self.assertEqual(list(cfg.skill_dir(self.home, alice["id"]).iterdir()), [])
        self.assertIn("`merge`", prompts.CHAT_ROLE)
        system = prompts.system_prompt(self.home)
        self.assertNotIn("`lark-cli --help`", system)
        self.assertNotIn("message.command", system)
        self.assertNotIn("expect.command", system)
        self.assertNotIn("## Other Chats", system)
        self.assertNotIn(f"agent:{lark['id']}", system)

        chat_prefix = prompts.turn_prefix(self.home, alice)
        self.assertNotIn("## Plugins", chat_prefix)
        self.assertIn("## Other Chats", chat_prefix)
        roster = chat_prefix.split("## Other Chats\n\n", 1)[1].split("\n\n", 1)[0]
        self.assertEqual(roster, f"- QQ sales → agent:{qq['id']}\n- Lark chat → agent:{lark['id']}")
        self.assertNotIn(f"agent:{alice['id']}", roster)
        self.assertNotIn("Local assistant", roster)
        self.assertIn("agent:chat-qq-1001", chat_prefix)
        self.assertIn("QQ sales", chat_prefix)
        self.assertIn(f"agent:{qq['id']}", chat_prefix)
        self.assertIn(f"agent:{lark['id']}", chat_prefix)
        self.assertIn(f"You are Chat `{alice['id']}`.", chat_prefix)
        self.assertIn("You interact with the user on this channel and are responsible for channel-related operations.", chat_prefix)
        self.assertIn("When the interaction involves non-channel work", chat_prefix)
        self.assertIn("as long as real-time interaction is not affected", chat_prefix)
        self.assertIn("refine the request and forward it to that channel's agent", chat_prefix)
        self.assertIn("use the `fork` tool to create a Task agent", chat_prefix)
        self.assertNotIn("The Task finds and loads relevant shared skills", chat_prefix)
        self.assertNotIn("A forked Task does not receive your current turn", chat_prefix)
        self.assertNotIn("tell the delegate who the original requester is", chat_prefix)
        self.assertNotIn("do not send further acknowledgement or closure messages", chat_prefix)
        self.assertIn(
            "You are Chat bound to channel `local`, account `alice` (channel address `channel:local:alice`).",
            chat_prefix,
        )
        self.assertIn(
            "For ordinary messages, prefer sending them to the channel through the `message` tool, "
            "which uses `send` to deliver the contents of `message`.",
            chat_prefix,
        )
        self.assertIn(
            "To reply to an inbound channel message, set the `message` tool's `target` to that message's `source` "
            "address (including its `:<peer>` suffix); the bare channel address has no peer and cannot route a reply.",
            chat_prefix,
        )
        self.assertIn("Local is built into the runtime", chat_prefix)
        self.assertNotIn("plugin local --help", chat_prefix)
        self.assertNotIn("Your home is", chat_prefix)
        self.assertNotIn("messages.jsonl", chat_prefix)
        self.assertNotIn("CLI by bash:", chat_prefix)
        self.assertNotIn("To send a channel message", chat_prefix)
        self.assertNotIn("CLI by Message:", chat_prefix)
        self.assertNotIn("{{channel}}", chat_prefix)
        self.assertNotIn("{{peer}}", chat_prefix)
        self.assertNotIn("expect.command", chat_prefix)
        self.assertNotIn("Top-level message tool fields", chat_prefix)
        self.assertNotIn("message.command", chat_prefix)
        self.assertNotIn("### qq", chat_prefix)
        self.assertNotIn("### lark", chat_prefix)
        self.assertNotIn("lark-cli --help", chat_prefix)
        self.assertNotIn("single linear conversation", chat_prefix)
        self.assertNotIn("A turn ends when you reply without calling any tool", chat_prefix)
        self.assertNotIn("Your editable context is stored in", chat_prefix)
        self.assertNotIn("Your runtime and plugin state is stored in", chat_prefix)
        self.assertNotIn("Your skills directory is", chat_prefix)
        self.assertNotIn("Your AGENT.md is stored in", chat_prefix)
        self.assertNotIn("## Your AGENT.md", chat_prefix)
        self.assertGreater(chat_prefix.index("## Other Chats"), chat_prefix.index("You are Chat `"))
        self.assertIn("## 你的人设", chat_prefix)
        self.assertIn("小鱼", chat_prefix)
        self.assertGreater(chat_prefix.index("## 你的人设"), chat_prefix.index("## Other Chats"))
        self.assertNotIn("## Your skill", chat_prefix)
        qq_prefix = prompts.turn_prefix(self.home, qq)
        self.assertIn("You are Chat bound to channel `qq`, account `1001`", qq_prefix)
        self.assertIn("which uses `send` to deliver the contents of `message`", qq_prefix)
        qq_block = (
            "### qq\n"
            "QQ bot private and group chats; gateway receiving, sending, user and group profiles, members, "
            "recalls, and media via CLI.\n"
            f"Path: {self.home / 'plugins' / 'external' / 'qq'}\n"
            "CLI: `multi-freehand plugin qq --help`"
        )
        self.assertIn(qq_block, qq_prefix)
        self.assertNotIn("messages.jsonl", qq_prefix)
        self.assertNotIn("CLI by bash:", qq_prefix)
        self.assertNotIn("To send a channel message", qq_prefix)
        self.assertNotIn("Top-level message tool fields", qq_prefix)
        self.assertNotIn("### local", qq_prefix)
        self.assertNotIn("### lark", qq_prefix)
        self.assertNotIn("account `alice`", qq_prefix)

        lark_prefix = prompts.turn_prefix(self.home, lark)
        self.assertIn("You are Chat bound to channel `lark`, account `default`", lark_prefix)
        self.assertIn("which uses `send` to deliver the contents of `message`", lark_prefix)
        lark_block = (
            "### lark\n"
            "Lark bot messages, reaction events, group chats, and inbound via lark-cli standard event long "
            "connection or native webhook; full capabilities through lark-cli.\n"
            f"Path: {self.home / 'plugins' / 'external' / 'lark'}\n"
            "CLI: `multi-freehand plugin lark --help`"
        )
        self.assertIn(lark_block, lark_prefix)
        self.assertNotIn("messages.jsonl", lark_prefix)
        self.assertNotIn("CLI by bash:", lark_prefix)
        self.assertNotIn("To send a channel message", lark_prefix)
        self.assertNotIn("Top-level message tool fields", lark_prefix)
        self.assertNotIn("### local", lark_prefix)
        self.assertNotIn("### qq", lark_prefix)

        task_prefix = prompts.turn_prefix(self.home, task)
        self.assertIn("You are Task `task-1`.", task_prefix)
        self.assertIn("keep the delegator updated promptly when you reach milestones", task_prefix)
        self.assertIn("You can view channels, but do not send messages to the user through channels afterwards.", task_prefix)
        self.assertNotIn("When you hit something you do not know how to handle", task_prefix)
        self.assertNotIn("Before starting work", task_prefix)
        self.assertNotIn("When you receive follow-up messages from the delegator", task_prefix)
        self.assertNotIn("Report your final result", task_prefix)
        self.assertNotIn("Your delegator is", task_prefix)
        self.assertNotIn("branch tree", task_prefix)
        self.assertNotIn("multi-freehand branch", task_prefix)
        self.assertNotIn("## Your skill", task_prefix)
        self.assertNotIn("Handle invoices.", task_prefix)
        self.assertNotIn("Your home is", task_prefix)
        self.assertNotIn("## Your AGENT.md", task_prefix)
        self.assertNotIn("You are Chat bound", task_prefix)
        self.assertNotIn("A turn ends when you reply without calling any tool", task_prefix)
        self.assertNotIn("## Plugins", task_prefix)
        self.assertNotIn("## Your channel", task_prefix)
        self.assertNotIn("raw inbound messages", task_prefix)
        self.assertNotIn("messages.jsonl", task_prefix)
        self.assertNotIn("### local", task_prefix)
        self.assertNotIn("## Other Chats", task_prefix)
        self.assertNotIn("## 你的人设", task_prefix)

        cfg.agent_file(self.home, alice["id"]).write_text("Prefer concise replies.\n", encoding="utf-8")
        dynamic_chat = prompts.turn_prefix(self.home, alice)
        self.assertIn("## Your AGENT.md\n\nPrefer concise replies.", dynamic_chat)
        self.assertGreater(dynamic_chat.index("## Your AGENT.md"), dynamic_chat.index("## Other Chats"))
        self.assertGreater(dynamic_chat.index("## Your AGENT.md"), dynamic_chat.index("## 你的人设"))
        cfg.agent_file(self.home, task["id"]).write_text("Remember the invoice policy.\n", encoding="utf-8")
        dynamic_task = prompts.turn_prefix(self.home, task)
        self.assertIn("## Your AGENT.md\n\nRemember the invoice policy.", dynamic_task)
        self.assertGreater(dynamic_task.index("## Your AGENT.md"), dynamic_task.index("You are Task `"))

    def test_plugin_turn_prefix_files_replace_registration_hooks(self) -> None:
        chat = self.create_chat("local", "alice", title="Prefix chat")
        task = self.create_task(title="Prefix task")
        plugin_dir = self.home / "plugins" / "internal" / "turn-prefix-probe"
        plugin_dir.mkdir(parents=True)
        (plugin_dir / "plugin.json").write_text(
            json.dumps(
                {
                    "kind": "internal",
                    "description": "Turn prefix probe.",
                    "cli": ["python3", "cli.py"],
                    "chatTurnPrefix": ["python3", "cli.py", "chat_hook"],
                    "taskTurnPrefix": ["python3", "cli.py", "task_hook"],
                }
            ),
            encoding="utf-8",
        )
        (plugin_dir / "cli.py").write_text(
            "import json, os, sys\n"
            "data = json.load(sys.stdin)\n"
            "agent = data.get('agent') or {}\n"
            "print(sys.argv[1] + ':' + str(os.environ.get('MULTI_FREEHAND_AGENT')) + ':' + str(agent.get('id')))\n",
            encoding="utf-8",
        )
        cfg.agent_file(self.home, chat["id"]).write_text("Chat note.\n", encoding="utf-8")
        cfg.agent_file(self.home, task["id"]).write_text("Task note.\n", encoding="utf-8")
        cfg.write_text(self.home / "shared/plugins/turn-prefix-probe/CHAT_PREFIX.md", "Shared Chat state.\n")
        (plugin_dir / "TASK_PREFIX.md").write_text("Shared Task state.\n", encoding="utf-8")
        chat_prefix = prompts.turn_prefix(self.home, chat)
        task_prefix = prompts.turn_prefix(self.home, task)
        expected_chat = "Shared Chat state."
        expected_task = "Shared Task state."
        self.assertIn(expected_chat, chat_prefix)
        self.assertNotIn("task_hook:", chat_prefix)
        self.assertGreater(chat_prefix.index(expected_chat), chat_prefix.index("## Other Chats"))
        self.assertGreater(chat_prefix.index("## Your AGENT.md"), chat_prefix.index(expected_chat))
        self.assertNotIn("## 你的人设", task_prefix)
        self.assertNotIn(expected_task, task_prefix)
        self.assertNotIn(expected_chat, task_prefix)
        self.assertNotIn("chat_hook:", task_prefix)
        self.assertNotIn("task_hook:", task_prefix)
        self.assertIn("## Your AGENT.md\n\nTask note.", task_prefix)

    def test_legacy_internal_prefix_hooks_are_never_invoked(self) -> None:
        chat = self.create_chat("local", "alice", title="Hook error chat")
        for name, mode in (("hook-fail", "fail"), ("hook-empty", "empty")):
            plugin_dir = self.home / "plugins" / "internal" / name
            plugin_dir.mkdir(parents=True)
            (plugin_dir / "plugin.json").write_text(
                json.dumps({
                    "kind": "internal",
                    "description": "Hook error probe.",
                    "cli": ["python3", "cli.py"],
                    "chatTurnPrefix": ["python3", "cli.py", mode],
                }),
                encoding="utf-8",
            )
            (plugin_dir / "cli.py").write_text(
                "import sys\n"
                "if sys.argv[1] == 'fail':\n"
                "    print('SECRET_PLUGIN_ERROR', file=sys.stderr); raise SystemExit(7)\n"
                "# The empty hook exits successfully without a contribution.\n",
                encoding="utf-8",
            )

        prefix = prompts.turn_prefix(self.home, chat)
        self.assertNotIn("## plugin_context_unavailable", prefix)
        self.assertNotIn("hook-fail:", prefix)
        self.assertNotIn("hook-empty:", prefix)
        self.assertNotIn("SECRET_PLUGIN_ERROR", prefix)

    def test_long_agent_md_adds_file_length_note(self) -> None:
        alice = self.create_chat("local", "alice")
        seen: list[str] = []

        def capture(agent):
            seen.append(json.dumps(agent.items, ensure_ascii=False))
            return text_step("done")

        push_script(
            alice["id"],
            tool_step("bash", {"command": "printf ok"}),
            capture,
            tool_step("bash", {"command": "printf ok"}),
            capture,
        )
        cfg.agent_file(self.home, alice["id"]).write_text("a" * 2048, encoding="utf-8")
        self.router.receive_external("local", "alice", message={"text": "first"})
        self.wait(alice["id"])
        cfg.agent_file(self.home, alice["id"]).write_text("a" * 2049, encoding="utf-8")
        self.router.receive_external("local", "alice", message={"text": "second"})
        self.wait(alice["id"])
        self.assertEqual(len(seen), 2)
        self.assertNotIn("Please tidy", seen[0])
        self.assertIn("[harness] turn prefix (rebuilt at the start of each turn and folded when the turn ends)", seen[1])
        self.assertIn("exceed 2,048 characters", seen[1])
        self.assertIn(f"`{cfg.agent_file(self.home, alice['id'])}`: 2049 characters", seen[1])
        self.assertIn("remove stale or duplicated content", seen[1])

    def test_prefix_length_notes_use_loaded_snapshot_and_reset_next_turn(self) -> None:
        alice = self.create_chat("local", "alice")
        paths = [
            self.home / "shared/plugins/memory/CHAT_PREFIX.md",
            self.home / "shared/plugins/social/CHAT_PREFIX.md",
            cfg.agent_file(self.home, alice["id"]),
        ]
        for index, path in enumerate(paths):
            cfg.write_text(path, "字" * (2049 + index))
        seen: list[str] = []

        def shorten_after_loading(agent):
            seen.append(json.dumps(agent.items, ensure_ascii=False))
            for path in paths:
                path.write_text("short", encoding="utf-8")
            return tool_step("bash", {"command": "printf ok"})

        push_script(alice["id"], shorten_after_loading, capture_step(seen, "done"),
                    capture_step(seen, "next turn"))
        self.router.receive_external("local", "alice", message={"text": "first"})
        self.wait(alice["id"])
        self.assertEqual(len(seen), 2)
        for text in seen:
            for index, path in enumerate(paths):
                self.assertIn(f"`{path}`: {2049 + index} characters", text)
        # The notes fold away along with the prefix instead of persisting.
        self.assertNotIn("exceed 2,048 characters",
                         cfg.transcript_path(self.home, alice["id"]).read_text())
        self.router.receive_external("local", "alice", message={"text": "second"})
        self.wait(alice["id"])
        self.assertEqual(len(seen), 3)
        self.assertNotIn("exceed 2,048 characters", seen[2])

    def test_worker_pending_message_note_fires_once_per_new_batch(self) -> None:
        alice = self.create_chat("local", "alice")
        task = self.create_task(title="Background work")
        chat_worker = runtime_worker.Worker(self.router, cfg.read_agent_record(self.home, alice["id"]))
        task_worker = runtime_worker.Worker(self.router, cfg.read_agent_record(self.home, task["id"]))

        def envelope(
            target_id: str,
            source: str = "channel:local:test-sender",
            *,
            delivery: str = "remind",
        ) -> dict:
            return {
                "source": source,
                "target": f"agent:{target_id}",
                "message": {"text": "queued while busy"},
                "description": "mid-turn arrival",
                "delivery": delivery,
            }

        # Nothing queued: no hint, and no ack state changes.
        self.assertEqual(chat_worker._pending_message_note(), "")
        self.assertEqual(
            self.router.take_unreminded_deliveries(alice["id"]),
            {"total": 0, "unreminded": 0},
        )

        # Only delivery=remind surfaces a hint; queue and steer deliveries do not.
        self.router._mailboxes.enqueue(alice["id"], envelope(alice["id"], f"agent:{task['id']}", delivery="queue"))
        self.router._mailboxes.enqueue(alice["id"], envelope(alice["id"], "plugin:router", delivery="steer"))
        self.router._mailboxes.enqueue(alice["id"], envelope(alice["id"], delivery="queue"))
        self.assertEqual(chat_worker._pending_message_note(), "")
        self.assertEqual(
            self.router.take_unreminded_deliveries(alice["id"]),
            {"total": 0, "unreminded": 0},
        )
        self.assertEqual(self.router.pending_agent_count(alice["id"]), 3)

        # Enqueue a remind-delivery message straight into the mailbox (no worker wake) for determinism.
        id_a = self.router._mailboxes.enqueue(alice["id"], envelope(alice["id"]))
        self.assertEqual(chat_worker._pending_message_note(), runtime_worker.PENDING_MESSAGE_NOTE)
        # The ack marker is now set: the interface reports the message, and the hook stays silent.
        self.assertEqual(
            self.router.take_unreminded_deliveries(alice["id"]),
            {"total": 1, "unreminded": 0},
        )
        self.assertEqual(chat_worker._pending_message_note(), "")

        # A remind-delivery agent message is a new unreminded batch and fires the hint too.
        self.router._mailboxes.enqueue(alice["id"], envelope(alice["id"], f"agent:{task['id']}"))
        self.assertEqual(chat_worker._pending_message_note(), runtime_worker.PENDING_MESSAGE_NOTE)

        # Cancellation cannot mask a later arrival (the edge case a turn-level high-water mark would miss).
        self.assertTrue(self.router._mailboxes.cancel_delivery(alice["id"], id_a))
        self.router._mailboxes.enqueue(alice["id"], envelope(alice["id"]))
        self.assertEqual(chat_worker._pending_message_note(), runtime_worker.PENDING_MESSAGE_NOTE)

        # Task agents cannot fork, so they never receive the hint even when a remind-delivery message arrives.
        self.router._mailboxes.enqueue(task["id"], envelope(task["id"]))
        self.assertEqual(task_worker._pending_message_note(), "")
        # The chat-only hook did not ack the task queue, so the router still sees one unreminded remind item.
        self.assertEqual(
            self.router.take_unreminded_deliveries(task["id"]),
            {"total": 1, "unreminded": 1},
        )

    def test_queued_message_surfaces_fork_hint_as_note(self) -> None:
        alice = self.create_chat("local", "alice")
        cfg.write_config(self.home, {**cfg.read_config(self.home), "status_line": False})
        captured: list[str] = []

        def enqueue_then_bash(agent):
            self.router.send(
                {
                    "source": "channel:local:test-sender",
                    "target": f"agent:{alice['id']}",
                    "message": {"text": "arrives while the first turn runs"},
                    "description": "mid-turn arrival",
                    "delivery": "remind",
                }
            )
            captured.append(json.dumps(agent.items, ensure_ascii=False))
            return tool_step("bash", {"command": "printf ok"})

        def snapshot(agent):
            captured.append(json.dumps(agent.items, ensure_ascii=False))
            return text_step("done")

        push_script(
            alice["id"],
            tool_step("bash", {"command": "printf ok"}),
            enqueue_then_bash,
            snapshot,
            text_step("acknowledged"),
        )
        self.router.receive_external("local", "alice", message={"text": "first"})
        self.wait(alice["id"])

        self.assertEqual(len(captured), 2)
        self.assertNotIn("New unread message", captured[0])
        self.assertIn("[harness] New unread message(s) are waiting", captured[1])
        self.assertIn("fork it to a Task agent", captured[1])
        self.assertNotIn("min elapsed", captured[1])

    def test_channel_receive_marks_delivery_for_pending_hint(self) -> None:
        alice = self.create_chat("local", "alice")
        captured: list[str] = []

        def receive_then_bash(agent):
            self.router.receive_external("local", "alice", message={"text": "arrives while busy"})
            return tool_step("bash", {"command": "printf ok"})

        def snapshot(agent):
            captured.append(json.dumps(agent.items, ensure_ascii=False))
            return text_step("done")

        push_script(
            alice["id"],
            tool_step("bash", {"command": "printf ok"}),
            receive_then_bash,
            snapshot,
            text_step("acknowledged"),
        )
        self.router.receive_external("local", "alice", message={"text": "first"})
        self.wait(alice["id"])

        self.assertEqual(len(captured), 1)
        self.assertIn("New unread message(s) are waiting", captured[0])
        self.assertIn("fork it to a Task agent", captured[0])

    def test_migrated_internal_plugins_cli_and_static_system_injection(self) -> None:
        chat = self.create_chat("local", "alice", title="Plugin chat")

        def run(plugin: str, operation: str, args: dict | None = None):
            output = plugins.run_cli(
                self.home,
                plugin,
                [operation, json.dumps(args or {}, ensure_ascii=False)],
                agent=f"agent:{chat['id']}",
            )
            return json.loads(output) if output.strip() else None

        run("persona", "revise", {"source": "test", "why": "coverage", "brief": "careful helper"})
        run("persona", "feel", {"feeling": "calm", "trigger": "test"})
        run("memory", "add", {"kind": "promise", "text": "finish the report"})
        lesson = run(
            "memory",
            "add",
            {
                "kind": "experience",
                "text": "always read the file",
                "description": "verify facts",
                "boundary": "before answering",
            },
        )
        source = run("memory", "add", {"kind": "event", "text": "unit test result"})
        reviewed = run(
            "memory",
            "review",
            {
                "memoryId": lesson["memoryId"],
                "action": "promote",
                "promoteCriteria": "tests pass",
                "evidence": [source["memoryId"]],
            },
        )
        self.assertEqual(reviewed["status"], "verified")
        state_file = self.home / "plugins" / "internal" / "memory" / "state" / "state.json"
        memory_state = json.loads(state_file.read_text(encoding="utf-8"))
        for item in memory_state["memories"]:
            if item.get("kind") == "experience":
                item["learnedAt"] = 0
        state_file.write_text(json.dumps(memory_state, ensure_ascii=False), encoding="utf-8")
        found_lessons = run("memory", "find", {"kind": "experience", "query": "read"})
        self.assertEqual([item["memoryId"] for item in found_lessons], [lesson["memoryId"]])
        person = run("social", "upsert", {"channel": "local", "externalUserId": "u-1", "displayName": "Bob"})
        run("social", "record", {"personId": person["personId"], "openLoop": "send follow-up"})

        ids = {plugin["id"] for plugin in plugin_registry.list_plugins(self.home)}
        self.assertTrue({"persona", "memory", "social"} <= ids)
        self.assertTrue({"local", "budget", "experience", "target"}.isdisjoint(ids))

        prompt = prompts.system_prompt(self.home)
        self.assertNotIn("Local channel: receive external messages", prompt)
        chat_prefix = prompts.turn_prefix(self.home, chat)
        self.assertIn("Local is built into the runtime", chat_prefix)
        self.assertIn("## 你的人设", chat_prefix)
        self.assertNotIn("careful helper", chat_prefix)
        self.assertNotIn("calm", chat_prefix)
        self.assertEqual(run("persona", "read")["profile"]["brief"], "careful helper")
        self.assertNotIn("careful helper", prompt)
        for description in (
            "Identity, expression, and mood records.",
            "Long-term events, promises, facts, and experiences.",
            "People, relationships, and follow-ups.",
        ):
            self.assertIn(description, prompt)
        for plugin in ("persona", "memory", "social"):
            self.assertIn(f"CLI: `multi-freehand plugin {plugin} --help`", prompt)
        for removed in ("budget", "experience", "target"):
            self.assertNotIn(f"multi-freehand plugin {removed}", prompt)
        self.assertNotIn("<operation>", prompt)
        self.assertNotIn("Operations:", prompt)
        self.assertNotIn("review:", prompt)
        self.assertNotIn("## Plugin `", prompt)
        for dynamic in (
            "careful helper",
            "calm",
            "finish the report",
            "always read the file",
            "verify facts",
            "send follow-up",
            "coverage",
        ):
            self.assertNotIn(dynamic, prompt)
        self.assertNotIn("todo", prompt.lower())

    def test_memory_limit_validation_and_social_open_loop_dedupe(self) -> None:
        chat = self.create_chat("local", "alice", title="Plugin limits")

        def run(plugin: str, operation: str, args: dict | None = None):
            output = plugins.run_cli(
                self.home,
                plugin,
                [operation, json.dumps(args or {}, ensure_ascii=False)],
                agent=f"agent:{chat['id']}",
            )
            return json.loads(output) if output.strip() else None

        now = int(time.time() * 1000)
        memories = [
            {
                "memoryId": f"m-{index}",
                "lineId": chat["id"],
                "kind": "event",
                "text": f"memory {index}",
                "learnedAt": now + index,
            }
            for index in range(25)
        ]
        cfg.write_json(self.home / "plugins" / "internal" / "memory" / "state" / "state.json", {"version": 1, "memories": memories})
        self.assertEqual(len(run("memory", "find", {"limit": 100})), 20)
        self.assertEqual([item["memoryId"] for item in run("memory", "find", {"limit": -5})], ["m-24"])
        for bad in (True, 3.9, "bad", "2", [1]):
            with self.assertRaisesRegex(plugin_registry.PluginError, "limit must be an integer"):
                run("memory", "find", {"limit": bad})

        person = run("social", "upsert", {"channel": "local", "externalUserId": "u-1", "displayName": "Bob"})
        first = run("social", "record", {"personId": person["personId"], "openLoop": "send follow-up"})
        self.assertEqual(len(first["loops"]), 1)
        repeated = run("social", "record", {"personId": person["personId"], "openLoop": "send follow-up"})
        self.assertEqual([item["loopId"] for item in repeated["loops"]], [first["loops"][0]["loopId"]])
        run("social", "record", {"personId": person["personId"], "closeLoopId": first["loops"][0]["loopId"]})
        reopened = run("social", "record", {"personId": person["personId"], "openLoop": "send follow-up"})
        self.assertEqual([item["status"] for item in reopened["loops"]], ["closed", "open"])
        with self.assertRaisesRegex(plugin_registry.PluginError, "openLoop is required"):
            run("social", "record", {"personId": person["personId"], "openLoop": "   "})

    def test_memory_and_social_events_do_not_summarize_legacy_state(self) -> None:
        chat = self.create_chat("local", "alice", title="Facts chat")
        other = self.create_chat("local", "bob", title="Other chat")

        def assert_no_events(agent):
            record = cfg.read_agent_record(self.home, agent["id"])
            for plugin in ("memory", "social"):
                result = json.loads(plugins.run_cli(
                    self.home, plugin, ["events"], agent=f"agent:{agent['id']}",
                    stdin_text=json.dumps({"agent": record}),
                ))
                self.assertEqual(result, {"events": []})

        assert_no_events(chat)

        now = int(time.time() * 1000)
        day = 86400000
        cfg.write_json(
            self.home / "plugins" / "internal" / "memory" / "state" / "state.json",
            {
                "version": 1,
                "memories": [
                    {
                        "memoryId": "old",
                        "lineId": chat["id"],
                        "kind": "event",
                        "text": "聊天旧记录",
                        "learnedAt": now - 10_000,
                    },
                    {
                        "memoryId": "other",
                        "lineId": other["id"],
                        "kind": "event",
                        "text": "别的线私有",
                        "learnedAt": now - 9_000,
                    },
                    {
                        "memoryId": "expired",
                        "lineId": chat["id"],
                        "kind": "event",
                        "text": "过期记忆",
                        "learnedAt": now - 8 * day,
                    },
                    {
                        "memoryId": "promise",
                        "lineId": chat["id"],
                        "kind": "promise",
                        "text": "今天交报告",
                        "dueAt": now - day,
                        "learnedAt": now - 1_000,
                    },
                    {
                        "memoryId": "new",
                        "lineId": chat["id"],
                        "kind": "event",
                        "text": "聊天新记录",
                        "learnedAt": now - 200,
                    },
                ],
            },
        )
        cfg.write_json(
            self.home / "plugins" / "internal" / "social" / "state" / "state.json",
            {
                "version": 1,
                "people": {
                    "p1": {
                        "personId": "p1",
                        "channel": "local",
                        "account": "alice",
                        "externalUserId": "u1",
                        "displayName": "Bob",
                        "relation": "friend",
                        "identities": [
                            {"channel": "local", "account": "alice", "externalUserId": "u1"}
                        ],
                        "notes": [],
                        "loops": [
                            {
                                "loopId": "closed",
                                "text": "已闭环",
                                "status": "closed",
                                "createdAt": now - 500,
                            },
                            {
                                "loopId": "newest",
                                "text": "最新未结",
                                "status": "open",
                                "createdAt": now - 600,
                            },
                            {
                                "loopId": "second",
                                "text": "第二新未结",
                                "status": "open",
                                "createdAt": now - 1_200,
                            },
                            {
                                "loopId": "third",
                                "text": "第三新未结",
                                "status": "open",
                                "createdAt": now - 2_400,
                            },
                            {
                                "loopId": "older",
                                "text": "较早未结",
                                "status": "open",
                                "createdAt": now - 4_800,
                            },
                        ],
                    }
                },
            },
        )
        assert_no_events(chat)
        assert_no_events(other)

    # ---- Chat binding ---------------------------------------------------------------------------------------------- #
    def test_empty_home_workbench_and_pet_share_delayed_local_replies(self) -> None:
        self.router.close()
        self.home = Path(self.tmp.name) / "empty"
        self.router = Router(self.home, agent_factory=factory)
        self.router.start()
        chat_id = "chat-local-default"
        for text in ["first", "second"]:
            push_script(chat_id, tool_step("message", {
                "source": "agent:" + chat_id, "target": "channel:local:default:viewer",
                "message": {"text": text + " reply"}, "delay_s": 0.5,
                "description": "reply after the turn",
            }), text_step("done"))
        conversations = {}
        for text in ["first", "second"]:
            conversations[text] = viewer.submit_chat(self.home, self.router, "default", text,
                                                     new_conversation=True)["conversationId"]
            self.wait(chat_id)
        self.wait_outbox("local", 2)
        for text, cid in conversations.items():
            self.assertEqual([r["text"] for r in viewer.pet_messages(self.home, "default", cid)["messages"]],
                             [text, text + " reply"])
        from multi_freehand.runtime.channel_workers import channel_worker_specs
        self.assertEqual(channel_worker_specs(self.home), {})
        self.assertEqual(plugin_registry.list_plugins(self.home), [])

    def test_chat_binding_and_explicit_channel_reply(self) -> None:
        with self.assertRaisesRegex(ValueError, "no Chat is bound"):
            self.router.receive_external("qq", "alice", peer="bob", text="hello")
        alice = self.create_chat("local", "alice", title="Local assistant")
        with self.assertRaisesRegex(ValueError, "already exists"):
            self.create_chat("local", "alice")
        push_script(
            alice["id"],
            tool_step(
                "message",
                {
                    "source": f"agent:{alice['id']}",
                    "target": "channel:local:alice:bob",
                    "message": {"text": "hello back"},
                    "description": "test message",
                },
            ),
            text_step("reply sent"),
        )
        result = self.router.receive_external("local", "alice", peer="bob", text="hello there")
        self.assertEqual(result["chat"], alice["id"])
        self.wait(alice["id"])
        outbox = self.wait_outbox("local", 1)
        self.assertEqual(len(outbox), 1)
        self.assertEqual(outbox[0]["target"], "channel:local:alice:bob")
        self.assertEqual(outbox[0]["source"], f"agent:{alice['id']}")
        self.assertEqual(outbox[0]["message"]["text"], "hello back")
        self.assertEqual(outbox[0]["message"], {"text": "hello back"})
        self.assertFalse(outbox[0].get("auto"))

        # A plain final assistant reply ends the turn without auto-delivering to the channel.
        push_script(alice["id"], text_step("plain final reply"))
        self.router.receive_external("local", "alice", peer="bob", text="second")
        self.wait(alice["id"])
        self.assertEqual(len(local_channel.replies(self.home)), 1)
        transcript = transcript_text(self.home, cfg.session_dir(self.home, alice["id"]))
        self.assertIn("hello there", transcript)
        self.assertIn("hello back", transcript)
        self.assertIn("plain final reply", transcript)
        prompt = cfg.system_prompt_path(self.home).read_text(encoding="utf-8")
        self.assertNotIn("## Other Chats", prompt)
        self.assertNotIn(f"agent:{alice['id']}", prompt)
        self.assertIn("not automatically sent to any channel", prompt)
        prefix = prompts.turn_prefix(self.home, alice)
        self.assertIn("## Other Chats\n\nNo other Chats are configured.", prefix)
        self.assertNotIn(f"- agent:{alice['id']}", prefix)
        self.assertNotIn("not automatically sent to any channel", prefix)

    def test_explicit_reply_can_end_with_empty_final_response(self) -> None:
        chat = self.create_chat("local", "alice", title="Explicit chat")
        push_script(
            chat["id"],
            tool_step(
                "message",
                {
                    "source": f"agent:{chat['id']}",
                    "target": "channel:local:alice:bob",
                    "message": {"text": "explicit reply"},
                    "description": "test message",
                },
            ),
            text_step(""),
        )
        self.router.receive_external("local", "alice", peer="bob", text="hello")
        self.wait(chat["id"])
        outbox = self.wait_outbox("local", 1)
        self.assertEqual(len(outbox), 1)
        self.assertEqual(outbox[0]["message"]["text"], "explicit reply")
        events = [event for event in events_of(self.home, chat["id"]) if event.get("kind") == "turn_end"]
        self.assertEqual(events[-1]["status"], "replied")
        self.assertEqual(events[-1]["summary"], "")

    # ---- channel plugins -------------------------------------------------------------------------------------------- #
    def test_plugin_registration_listing_and_channel_cli(self) -> None:
        plugin_dir = self.home / "plugins" / "external" / "echo"
        plugin_dir.mkdir(parents=True)
        (plugin_dir / "plugin.json").write_text(
            json.dumps(
                {
                    "kind": "external",
                    "storage": "../../_shared/storage.py",
                    "description": "Echo channel plugin.",
                    "cli": ["python3", "cli.py"],
                    "system": ["python3", "cli.py", "system"],
                }
            ),
            encoding="utf-8",
        )
        (plugin_dir / "cli.py").write_text(
            "import json, os, sys\n"
            "from pathlib import Path\n"
            "if len(sys.argv) > 1 and sys.argv[1] == 'system':\n"
            "    print('CLI: `multi-freehand plugin echo --help`')\n"
            "    raise SystemExit(0)\n"
            "if len(sys.argv) > 1 and sys.argv[1] in ('--help', '-h'):\n"
            "    print('echo plugin help')\n"
            "    raise SystemExit(0)\n"
            "home = Path(os.environ['MULTI_FREEHAND_HOME'])\n"
            "record = {'args': sys.argv[1:], 'agent': os.environ.get('MULTI_FREEHAND_AGENT', '')}\n"
            "with open(home / 'echo_plugin_calls.jsonl', 'a', encoding='utf-8') as f:\n"
            "    f.write(json.dumps(record) + '\\n')\n"
            "print('ok')\n",
            encoding="utf-8",
        )
        ids = {p["id"] for p in plugin_registry.list_plugins(self.home)}
        self.assertTrue({"qq", "lark", "bili", "persona", "memory", "social", "echo"} <= ids)
        self.assertTrue({"local", "budget", "experience", "target"}.isdisjoint(ids))
        chat = self.create_chat("echo", "acct", title="Echo chat")
        prompt = prompts.system_prompt(self.home)
        self.assertNotIn("multi-freehand plugin echo --help", prompt)
        self.assertNotIn("Echo channel plugin.", prompt)
        prefix = prompts.turn_prefix(self.home, chat)
        self.assertIn("multi-freehand plugin echo --help", prefix)
        self.assertIn("Echo channel plugin.", prefix)
        self.assertIn("CLI: `multi-freehand plugin echo --help`", prefix)
        self.assertNotIn("CLI by bash:", prefix)
        self.assertNotIn("CLI by Message:", prefix)
        self.assertNotIn("replaceable platform adapter", prefix)

        env = {
            **os.environ,
            "MULTI_FREEHAND_HOME": str(self.home),
            "PYTHONPATH": str(REPO_ROOT),
        }
        listed = subprocess.run(
            [sys.executable, "-m", "multi_freehand", "plugins"],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("echo", listed.stdout)
        self.assertNotRegex(listed.stdout, r"(?m)^local  \[")
        helped = subprocess.run(
            [sys.executable, "-m", "multi_freehand", "plugin", "echo", "--help"],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(helped.stdout.strip(), "echo plugin help")

        queued = self.router.send(
            {
                "source": f"agent:{chat['id']}",
                "target": "channel:echo:acct:peer-1",
                "message": {"text": "hello channel"},
                "description": "hello channel",
            }
        )
        self.assertTrue(queued.get("queued"))
        job = self.router.channel_take_ready("echo", "acct")
        self.assertEqual(job["id"], queued["id"])
        self.assertEqual(job["message"], {"text": "hello channel"})
        self.assertEqual(self.router.channel_send_result(job["id"], "ok"), {"updated": True, "id": job["id"], "stage": "removed"})
        self.assertEqual(self.router.channel_take_ready("echo", "acct"), None)
        push_script(chat["id"], text_step("reply through plugin"))
        self.router.receive_external("echo", "acct", peer="peer-1", text="incoming")
        self.wait(chat["id"])
        plugins.run_cli(self.home, "echo", ["ping"])
        calls = [
            json.loads(line)
            for line in (self.home / "echo_plugin_calls.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.assertEqual(calls[-1]["args"], ["ping"])
        self.assertFalse(any(call["args"][:1] == ["deliver"] for call in calls))

    def test_message_tool_channel_send_uses_platform_target(self) -> None:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        captured: list[tuple[str, str, dict]] = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):  # noqa: D401
                return

            def do_POST(self) -> None:
                length = int(self.headers.get("content-length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                path = self.path.split("?", 1)[0]
                captured.append((path, self.path, body))
                if path == "/qq/token":
                    payload = {"access_token": "qq-token"}
                elif path.startswith("/qq/v2/groups/") and path.endswith("/messages"):
                    payload = {"id": "qq-msg-1"}
                else:
                    payload = {"error": "unexpected", "path": path}
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            cfg.write_json(
                self.home / "plugins" / "external" / "qq" / "state" / "accounts" / "default.json",
                {"appId": "qq-app", "appSecret": "qq-secret"},
            )
            cfg.write_json(
                self.home / "plugins" / "external" / "qq" / "state" / "config.json",
                {
                    "accounts": {
                        "default": {
                            "listen": False,
                            "baseURL": f"{base}/qq",
                            "tokenURL": f"{base}/qq/token",
                        }
                    }
                },
            )
            cfg.write_json(
                self.home / "plugins" / "external" / "qq" / "state" / "state.json",
                {
                    "conversations": {
                        "default:group_1": {"account": "default", "target": "group_1", "scope": "group"}
                    }
                },
            )
            self.start_channel_worker("qq", "default")
            self.router.send(
                {
                    "source": "channel:local:test-sender",
                    "target": "channel:qq:default:group_1",
                    "message": {"text": "qq hello"},
                    "description": "qq hello",
                    "timeout_s": 10,
                }
            )
            self.wait_channel_idle()
            self.wait_until(lambda: len(captured) >= 2, message="qq send did not reach the API")
        finally:
            pass
        qq_calls = [item for item in captured if item[0] == "/qq/v2/groups/group_1/messages"]
        self.assertEqual(len(qq_calls), 1)
        self.assertEqual(qq_calls[0][2]["content"], "qq hello")

        lark_help = plugins.run_cli(self.home, "lark", ["--help"])
        for removed in ("chats", "history", "members", "native", "status"):
            self.assertNotIn(f"  {removed}:", lark_help)
        self.assertIn("  send:", lark_help)
        self.assertIn("lark-cli", lark_help)
        bili_help = plugins.run_cli(self.home, "bili", ["--help"])
        for removed in ("native", "reply", "recommend", "login", "status", "chats", "messages", "comment"):
            self.assertNotIn(f"  {removed}:", bili_help)
        self.assertIn("  send:", bili_help)
        self.assertIn("  poll:", bili_help)
        qq_help = plugins.run_cli(self.home, "qq", ["--help"])
        self.assertNotIn("  status:", qq_help)
        self.assertIn("  send:", qq_help)
        message_tool = next(tool for tool in runtime_agent.tool_specs() if tool["name"] == "message")
        message_description = message_tool["description"]
        self.assertEqual(
            message_description,
            "Send a message to an agent or an external channel. Returns an id once the message is accepted.",
        )
        for param in (
            "source",
            "target",
            "description",
            "timeout_s",
            "attachment",
            "expect",
            "delivery",
            "delay_s",
        ):
            self.assertNotIn(param, message_description)
        self.assertNotIn("router-managed", message_description.lower())
        self.assertEqual(
            message_tool["parameters"]["required"],
            ["source", "target", "delivery", "description", "message"],
        )
        message_props = message_tool["parameters"]["properties"]
        self.assertEqual(
            list(message_props),
            [
                "source",
                "target",
                "delivery",
                "description",
                "message",
                "attachment",
                "expect",
                "delay_s",
                "timeout_s",
            ],
        )
        for field in (
            "source",
            "target",
            "delivery",
            "description",
            "message",
            "attachment",
            "expect",
            "delay_s",
            "timeout_s",
        ):
            self.assertTrue(str(message_props[field].get("description") or "").strip())
        self.assertIs(message_props["attachment"].get("additionalProperties"), True)
        self.assertNotIn(
            "The target sees it only during the current turn",
            message_props["attachment"]["description"],
        )
        self.assertEqual(
            message_props["delay_s"]["description"],
            "Optional delay in seconds before delivery, for scheduled reminders or checking back later.",
        )
        self.assertEqual(
            message_props["description"]["description"],
            "Required short string describing this message's purpose.",
        )
        timeout_desc = message_props["timeout_s"]["description"]
        for needle in (
            "Optional",
            "If delay_s is set, the timeout starts when the delay ends",
            "If expect is set, the transaction ends upon receiving a matching reply",
            "otherwise it ends when the message is consumed by the target",
        ):
            self.assertIn(needle, timeout_desc)
        self.assertNotIn("send-and-reply", timeout_desc)
        self.assertNotIn("delivery_start", timeout_desc)
        self.assertNotIn("Timing starts", timeout_desc)
        self.assertNotIn("expect_timeout", timeout_desc)
        for field in ("message", "expect"):
            self.assertNotIn("timeout_s", message_props[field].get("properties", {}))
            self.assertNotIn("description", message_props[field].get("properties", {}))
        self.assertEqual(
            message_props["message"]["description"],
            "Persistent pure key-value map entering the target's conversation context.",
        )
        self.assertEqual(
            message_props["expect"]["description"],
            "Optional pure key-value map that an agent target's reply to source must satisfy before the "
            "target ends its turn. It is a flat, single-level map: each key is an expected reply field "
            "name, and its value explains the expected content of that field. Do not set expect on "
            "notification or acknowledgement-only messages.",
        )
        delivery_desc = message_props["delivery"]["description"]
        for mode in ("queue", "steer", "remind"):
            self.assertIn(mode, delivery_desc)
        self.assertEqual(message_props["delivery"]["enum"], ["queue", "steer", "remind"])
        self.assertIn("new turn", delivery_desc)
        self.assertIn("next step", delivery_desc)
        self.assertIn("pending-message reminder", delivery_desc)
        self.assertNotIn("inject", delivery_desc)

    def test_plugin_help_is_self_contained(self) -> None:
        lark_help = plugins.run_cli(self.home, "lark", ["--help"])
        for needle in (
            "lark-cli im +messages-send",
            "markdown",
            "videoCover",
            "msgType",
            "message.message_id",
            "webhookPort",
            "verificationToken",
            "duplicate",
            "plugins/external/lark/state/accounts",
            "states/<chat-id>/lark/recent-sends.json",
            "sender messaged by this bot within 1 hour -> remind",
            "states/<chat-id>/lark/messages.jsonl",
            "delivery=none",
            "24 hours",
            "verify",
        ):
            self.assertIn(needle, lark_help)

        bili_help = plugins.run_cli(self.home, "bili", ["--help"])
        for needle in (
            "bili --help",
            "bili-python",
            "bilibili_api",
            "from bili_auth import credential",
            "bilibili-cli",
            "target   string (required)",
            "comment:<video>",
            "msgfeed/reply",
            "msgfeed/at",
            "image?",
            "sent=false",
            "poll.replayUnread",
            "apiURL",
            "plugins/external/bili/state/accounts",
            "sessdata",
            "bili/delivery.json",
            "states/<chat-id>/bili/followings.json",
            "Inbound message archive:",
            "states/<chat-id>/bili/messages.jsonl",
            "delivery=none",
            "24 hours",
            "login-start",
            "verify",
        ):
            self.assertIn(needle, bili_help)

        qq_help = plugins.run_cli(self.home, "qq", ["--help"])
        for needle in (
            "target (required)",
            "scope?",
            "fileType",
            "fileInfo",
            "fileName?",
            "messageId",
            "replyTo",
            "states/<chat-id>/qq/recent-sends.json",
            "sender messaged by this bot within 1 hour -> remind",
            "states/<chat-id>/qq/messages.jsonl",
            "delivery=none",
            "24 hours",
        ):
            self.assertIn(needle, qq_help)

        memory_help = plugins.run_cli(self.home, "memory", ["--help"])
        for needle in ("kind", "dueDate", "memoryId", "promoteCriteria", "rejectReason"):
            self.assertIn(needle, memory_help)

        persona_help = plugins.run_cli(self.home, "persona", ["--help"])
        for needle in ("source 必填", "why 必填", "feeling 必填", "trigger?", "profile.history"):
            self.assertIn(needle, persona_help)

        social_help = plugins.run_cli(self.home, "social", ["--help"])
        for needle in ("externalUserId", "personId", "closeLoopId", "otherPersonId", "identities"):
            self.assertIn(needle, social_help)

    def test_budget_config_is_router_owned_not_persona_legacy(self) -> None:
        chat = self.create_chat("local", "alice", title="Budget chat")
        cfg.write_json(
            self.home / "plugins" / "internal" / "persona" / "state" / "config.json",
            {"budget": {"enabled": False, "target": f"agent:{chat['id']}", "limitUsd": 1}},
        )
        push_script(chat["id"], text_step("noted default budget"))
        delivered = self.router.poll_once(now_ms=1_000_000)
        self.wait(chat["id"])
        self.assertEqual(len(delivered), 1)
        state = json.loads((self.home / "runtime" / "budget.json").read_text(encoding="utf-8"))
        self.assertEqual(state["lastTarget"], f"agent:{chat['id']}")
        self.assertEqual(state["balanceYuan"], 100.0)
        self.assertEqual(state["capYuan"], 100.0)
        self.assertEqual(state["spentTodayYuan"], 0.0)
        self.assertEqual(state["today"], "1970-01-01")
        turn_starts = [e for e in events_of(self.home, chat["id"]) if e.get("kind") == "turn_start"]
        wake_input = turn_starts[-1]["inputs"][0]
        self.assertNotIn("预算", wake_input["message"]["text"])
        self.assertEqual(
            wake_input["attachment"]["budget"],
            {
                "balanceYuan": 100.0,
                "capYuan": 100.0,
            },
        )
        config = cfg.read_config(self.home)
        config["budget"] = {"enabled": False}
        cfg.write_config(self.home, config)
        self.assertEqual(self.router.poll_once(now_ms=2_000_000), [])

    def test_router_wake_omits_events_and_preserves_manual_event_queries(self) -> None:
        chat = self.create_chat("local", "event-reader")
        other = self.create_chat("local", "event-other")
        config = cfg.read_config(self.home)
        config["budget"] = {"enabled": True, "target": f"agent:{chat['id']}",
                            "capYuan": 100, "thresholdYuan": 80, "intervalSeconds": 300}
        cfg.write_config(self.home, config)
        result = json.loads(plugins.run_cli(self.home, "memory", [
            "add", json.dumps({"kind": "event", "scope": "global", "text": "not injected"})],
            agent=f"agent:{other['id']}"))
        start = int(time.time() * 1000) + 310_000
        with patch.object(self.router, "send", side_effect=RuntimeError("delivery failed")):
            self.assertEqual(self.router.poll_once(now_ms=start), [])
        seen_path = self.home / "runtime" / "plugin-event-seen.json"
        self.assertFalse(seen_path.exists())
        def wake(agent, at):
            config["budget"]["target"] = f"agent:{agent['id']}"
            cfg.write_config(self.home, config)
            push_script(agent["id"], text_step("Nothing to do."))
            self.assertEqual(len(self.router.poll_once(now_ms=at)), 1)
            self.wait(agent["id"])
            return [e for e in events_of(self.home, agent["id"]) if e["kind"] == "turn_start"][-1]["inputs"][0]
        first = wake(chat, start + 301_000)
        self.assertNotIn("facts", first["attachment"])
        self.assertNotIn("events", first["attachment"])
        self.assertFalse(seen_path.exists())
        batch = json.loads(plugins.run_cli(
            self.home, "memory", ["events"], agent=f"agent:{chat['id']}",
            stdin_text=json.dumps({"agent": cfg.read_agent_record(self.home, chat["id"])}),
        ))
        event = batch["events"][0]
        self.assertEqual(event["resourceId"], result["memoryId"])
        self.assertEqual(event["actor"], f"agent:{other['id']}")
        self.assertNotIn("not injected", json.dumps(first))
        self.assertNotIn(result["memoryId"], transcript_text(self.home, cfg.session_dir(self.home, chat["id"])))
        # Existing deployment markers are left untouched and no longer consulted.
        cfg.write_json(seen_path, {chat["id"]: {"memory": [event["id"]]}})
        old_seen = seen_path.read_bytes()
        again = wake(chat, start + 602_000)
        self.assertNotIn("events", again["attachment"])
        second_reader = wake(other, start + 903_000)
        self.assertNotIn("events", second_reader["attachment"])
        self.assertEqual(seen_path.read_bytes(), old_seen)

    def test_router_budget_wake_does_not_execute_event_hooks(self) -> None:
        chat = self.create_chat("local", "alice", title="Budget chat")
        plugins.run_cli(self.home, "persona", ["feel", '{"feeling":"calm","trigger":"test"}'], agent="channel:local:test-sender")
        fact_dir = self.home / "plugins" / "internal" / "facts-probe"
        fact_dir.mkdir(parents=True)
        (fact_dir / "plugin.json").write_text(
            json.dumps(
                {
                    "kind": "internal",
                    "description": "Fact probe.",
                    "cli": ["python3", "cli.py"],
                    "events": ["python3", "cli.py", "events"],
                }
            ),
            encoding="utf-8",
        )
        (fact_dir / "cli.py").write_text(
            "import json, os, sys\n"
            "from pathlib import Path\n"
            "Path('events-called').touch()\n"
            "data = json.load(sys.stdin)\n"
            "print(json.dumps({'events': [{'id': 'probe', 'seq': 1, 'at': 1234,"
            " 'actor': os.environ.get('MULTI_FREEHAND_AGENT'), 'type': 'probe.update',"
            " 'resourceId': data['agent']['id']}]}))\n",
            encoding="utf-8",
        )
        cfg.write_config(
            self.home,
            {
                **cfg.read_config(self.home),
                "pricing_per_token": {"input": 0, "cached_input": 0, "cache_write": 0, "output": 0},
                "budget": {
                    "enabled": True,
                    "target": f"agent:{chat['id']}",
                    "capYuan": 100,
                    "refillYuanPerMinute": 1,
                    "usdToCny": 7,
                    "thresholdYuan": 80,
                    "intervalSeconds": 300,
                },
            },
        )
        session = cfg.session_dir(self.home, chat["id"])
        push_script(chat["id"], text_step("noted budget"))
        t0 = int(time.time() * 1000)
        delivered = self.router.poll_once(now_ms=t0)
        self.wait(chat["id"])
        self.assertEqual(len(delivered), 1)
        self.assertEqual(delivered[0]["delivered"], "agent")
        self.assertEqual(delivered[0]["agent"], chat["id"])
        transcript = transcript_text(self.home, session)
        self.assertIn("source: plugin:router", transcript)
        self.assertIn("You are awake.", transcript)
        self.assertNotIn("定期醒来", transcript)
        self.assertNotIn("预算", transcript)
        turn_starts = [event for event in events_of(self.home, chat["id"]) if event.get("kind") == "turn_start"]
        attachment = turn_starts[-1]["inputs"][0]["attachment"]
        self.assertEqual(attachment["budget"], {"balanceYuan": 100.0, "capYuan": 100.0})
        self.assertNotIn("events", attachment)
        self.assertFalse((fact_dir / "events-called").exists())
        self.assertNotIn("facts", attachment)

        state_path = self.home / "runtime" / "budget.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(state["lastNoticeKind"], "high")
        self.assertEqual(state["lastTarget"], f"agent:{chat['id']}")
        self.assertEqual(state["balanceYuan"], 100.0)
        self.assertEqual(state["spentTodayYuan"], 0.0)
        self.assertEqual(state["sentCount"], 1)
        self.assertEqual(state["lastSentAt"], t0)

        t1 = t0 + 60_000
        self.record_model_cost(session, 9.5, t1 / 1000.0)
        self.assertEqual(self.router.poll_once(now_ms=t1), [])
        state = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(state["balanceYuan"], 33.5)
        self.assertEqual(state["spentTodayYuan"], 66.5)
        self.assertEqual(state["lastSentAt"], t0)

        t2 = t1 + 120_000
        self.record_model_cost(session, 5.0, t2 / 1000.0)
        self.assertEqual(self.router.poll_once(now_ms=t2), [])
        state = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(state["balanceYuan"], 0.5)
        self.assertEqual(state["spentTodayYuan"], 101.5)
        self.assertEqual(state["lastSentAt"], t0)
        self.assertEqual(state["lastNoticeKind"], "high")
        self.assertNotIn("预算提醒", transcript_text(self.home, session))

        # A pending delivery on the target postpones the next high-balance wake.
        self.router._mailboxes.enqueue(
            chat["id"],
            {
                "source": "channel:local:test-sender",
                "target": f"agent:{chat['id']}",
                "delivery": "queue",
                "message": {"text": "hold"},
            },
        )
        t3 = t2 + 5_000_000
        self.assertEqual(self.router.poll_once(now_ms=t3), [])
        self.router.take_agent_pending(chat["id"])
        state = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertAlmostEqual(state["balanceYuan"], 0.5 + 5_000_000 / 60_000, places=4)
        self.assertEqual(state["lastSentAt"], t0)

        # Even a broken event provider cannot interfere with later wakes.
        (fact_dir / "cli.py").write_text(
            "from pathlib import Path\n"
            "Path('events-called').touch()\n"
            "raise RuntimeError('event provider unavailable')\n",
            encoding="utf-8",
        )
        t4 = t3 + 1000
        push_script(chat["id"], text_step("noted edited"))
        edited = self.router.poll_once(now_ms=t4)
        self.wait(chat["id"])
        self.assertEqual(len(edited), 1)
        turn_starts = [event for event in events_of(self.home, chat["id"]) if event.get("kind") == "turn_start"]
        edited_input = turn_starts[-1]["inputs"][0]
        self.assertEqual(edited_input["message"], {"text": "You are awake."})
        self.assertNotIn("定期醒来", edited_input["message"]["text"])
        self.assertIn("budget", edited_input["attachment"])
        self.assertNotIn("events", edited_input["attachment"])
        self.assertFalse((fact_dir / "events-called").exists())

        # Budget wakes only go to Chat agents; a non-Chat target is ignored and Tasks are never woken.
        task = self.create_task(title="Not woken")
        config = cfg.read_config(self.home)
        config["budget"]["target"] = "channel:local:test-sender"
        cfg.write_config(self.home, config)
        push_script(chat["id"], text_step("noted chat only"))
        chat_only = self.router.poll_once(now_ms=t4 + 301_000)
        self.wait(chat["id"])
        self.assertEqual(len(chat_only), 1)
        self.assertEqual(chat_only[0]["agent"], chat["id"])
        self.assertEqual(self.router.pending_agent_count(task["id"]), 0)
        self.assertFalse(
            any(
                "预算提醒" in json.dumps(event) or "定期醒来" in json.dumps(event)
                for event in events_of(self.home, task["id"])
            )
        )

    def test_pet_budget_includes_today_even_when_wake_is_disabled(self) -> None:
        chat = self.create_chat()
        self.record_model_cost(cfg.session_dir(self.home, chat["id"]), 2, time.time())
        for enabled in [False, True]:
            cfg.write_config(self.home, {**cfg.read_config(self.home), "budget": {
                "enabled": enabled, "usdToCny": 7, "capYuan": 50}})
            before = self.router._load_budget_state()
            info = self.router.pet_status()
            self.assertEqual(info["balance"], 36 if enabled else None)
            self.assertEqual(info["spent"], 14)
            self.assertEqual(info["cap"], 50)
            self.assertEqual(self.router._load_budget_state(), before)

    def test_unknown_model_cost_only_marks_its_own_day(self) -> None:
        chat = self.create_chat()
        session = cfg.session_dir(self.home, chat["id"])
        lt = time.localtime()
        today_ms = int(time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 12, 0, 0, 0, 0, -1)) * 1000)
        tomorrow_ms = today_ms + 86_400_000
        self.record_model_cost(session, None, (today_ms - 86_400_000) / 1000.0)
        self.record_model_cost(session, 2.0, today_ms / 1000.0)
        tracker = ModelUsageTracker(self.home)
        self.assertEqual(tracker.refresh(today_ms), (2.0, 2.0, True))
        self.record_model_cost(session, None, today_ms / 1000.0)
        self.assertEqual(tracker.refresh(today_ms), (2.0, 2.0, False))
        self.assertEqual(tracker.refresh(tomorrow_ms), (2.0, 0.0, True))

    def test_router_budget_initializes_from_current_model_cost(self) -> None:
        chat = self.create_chat("local", "existingcost")
        cfg.write_config(
            self.home,
            {
                **cfg.read_config(self.home),
                "budget": {
                    "enabled": True,
                    "target": f"agent:{chat['id']}",
                    "capYuan": 100,
                    "usdToCny": 7,
                },
            },
        )
        session = cfg.session_dir(self.home, chat["id"])
        t0 = 1_000_000
        self.record_model_cost(session, 20.0, t0 / 1000.0)
        self.assertEqual(self.router.poll_once(now_ms=t0), [])
        state_path = self.home / "runtime" / "budget.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(state["spentTodayYuan"], 140.0)
        self.assertEqual(state["balanceYuan"], 0.0)
        self.assertEqual(state["capYuan"], 100.0)
        self.assertEqual(self.router.pending_agent_count(chat["id"]), 0)

    def test_router_budget_wallet_uses_unified_clock_and_resets_daily(self) -> None:
        chat = self.create_chat("local", "wallet")
        cfg.write_config(
            self.home,
            {
                **cfg.read_config(self.home),
                "pricing_per_token": {"input": 0, "cached_input": 0, "cache_write": 0, "output": 0},
                "budget": {
                    "enabled": True,
                    "target": f"agent:{chat['id']}",
                    "thresholdYuan": 80,
                    "intervalSeconds": 3600,
                },
            },
        )
        session = cfg.session_dir(self.home, chat["id"])
        state_path = self.home / "runtime" / "budget.json"

        push_script(chat["id"], text_step("wallet start"))
        t0 = 1_000_000
        self.assertEqual(len(self.router.poll_once(now_ms=t0)), 1)
        self.wait(chat["id"])
        state = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(state["balanceYuan"], 100.0)
        self.assertEqual(state["capYuan"], 100.0)
        self.assertEqual(state["spentTodayYuan"], 0.0)

        self.record_model_cost(session, 15.0, (t0 + 1000) / 1000.0)
        self.router._clock_budget_poll = True
        with patch.object(self.router, "_poll_budget_if_due"):
            self.router._tick_runtime((t0 + 1000) / 1000.0)
            state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(state["balanceYuan"], 0.0)
            self.assertEqual(state["spentTodayYuan"], 105.0)

            self.router._tick_runtime((t0 + 61_000) / 1000.0)
            state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertAlmostEqual(state["balanceYuan"], 1.0, places=4)
            self.assertEqual(state["spentTodayYuan"], 105.0)

            self.router._tick_runtime((t0 + 61_000 + 12_000_000) / 1000.0)
            state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(state["balanceYuan"], 100.0)
            self.assertEqual(state["spentTodayYuan"], 105.0)

            next_day_ms = t0 + 86_400_000
            self.record_model_cost(session, 1.0, next_day_ms / 1000.0)
            self.router._tick_runtime(next_day_ms / 1000.0)
            state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(
                state["today"],
                time.strftime("%Y-%m-%d", time.localtime(next_day_ms / 1000.0)),
            )
            self.assertEqual(state["spentTodayYuan"], 7.0)
            self.assertEqual(state["balanceYuan"], 93.0)

    def test_router_budget_clamps_balance_between_zero_and_cap(self) -> None:
        chat = self.create_chat("local", "clamp")
        cfg.write_config(
            self.home,
            {
                **cfg.read_config(self.home),
                "pricing_per_token": {"input": 0, "cached_input": 0, "cache_write": 0, "output": 0},
                "budget": {
                    "enabled": True,
                    "target": f"agent:{chat['id']}",
                    "capYuan": 10,
                    "refillYuanPerMinute": 1,
                    "usdToCny": 1,
                    "thresholdYuan": 8,
                    "intervalSeconds": 60,
                },
            },
        )
        session = cfg.session_dir(self.home, chat["id"])
        state_path = self.home / "runtime" / "budget.json"

        def last_budget() -> dict:
            turn_starts = [
                event for event in events_of(self.home, chat["id"]) if event.get("kind") == "turn_start"
            ]
            return turn_starts[-1]["inputs"][0]["attachment"]["budget"]

        push_script(chat["id"], text_step("noted cap"))
        tomorrow = datetime.now() + timedelta(days=1)
        t0 = int(tomorrow.replace(hour=12, minute=0, second=0, microsecond=0).timestamp() * 1000)
        self.assertEqual(len(self.router.poll_once(now_ms=t0)), 1)
        self.wait(chat["id"])

        t1 = t0 + 121_000
        self.record_model_cost(session, 25.0, t1 / 1000.0)
        self.assertEqual(self.router.poll_once(now_ms=t1), [])
        state = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(state["balanceYuan"], 0.0)
        self.assertEqual(state["capYuan"], 10.0)
        self.assertEqual(state["spentTodayYuan"], 25.0)

        t2 = t1 + 1000
        self.assertEqual(self.router.poll_once(now_ms=t2), [])
        state = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertAlmostEqual(state["balanceYuan"], 1.0 / 60.0, places=6)
        self.assertEqual(state["spentTodayYuan"], 25.0)

        t3 = t2 + 3_600_000
        push_script(chat["id"], text_step("noted capped wallet"))
        self.assertEqual(len(self.router.poll_once(now_ms=t3)), 1)
        self.wait(chat["id"])
        state = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(state["balanceYuan"], 10.0)
        self.assertEqual(state["spentTodayYuan"], 25.0)
        self.assertEqual(
            last_budget(),
            {
                "balanceYuan": 10.0,
                "capYuan": 10.0,
            },
        )
        self.assertEqual(self.router._budget_settings()["thresholdYuan"], 8.0)

    def test_router_budget_usage_counts_journal_calls_once_not_copied_task_meta(self) -> None:
        chat = self.create_chat("local", "ledger")
        cfg.write_config(
            self.home,
            {
                **cfg.read_config(self.home),
                "budget": {
                    "enabled": True,
                    "target": f"agent:{chat['id']}",
                    "capYuan": 100,
                    "usdToCny": 7,
                    "thresholdYuan": 20,
                    "intervalSeconds": 3600,
                },
            },
        )
        t0 = 1_000_000
        chat_session = cfg.session_dir(self.home, chat["id"])
        self.record_model_cost(chat_session, 10.0, t0 / 1000.0)
        task = self.create_task()
        task_dir = cfg.session_dir(self.home, task["id"])
        self.assertFalse((task_dir / "log" / "journal.jsonl").exists())
        self.record_model_cost(task_dir, 1.0, t0 / 1000.0)
        push_script(chat["id"], text_step("accounted"))
        delivered = self.router.poll_once(now_ms=t0)
        self.wait(chat["id"])
        self.assertEqual(len(delivered), 1)
        state = json.loads(
            (self.home / "runtime" / "budget.json").read_text(encoding="utf-8")
        )
        self.assertEqual(state["spentTodayYuan"], 77.0)
        self.assertEqual(state["lastTotalCostYuan"], 77.0)
        self.assertEqual(state["balanceYuan"], 23.0)
        turn_starts = [e for e in events_of(self.home, chat["id"]) if e.get("kind") == "turn_start"]
        journal_input = turn_starts[-1]["inputs"][0]
        self.assertEqual(journal_input["attachment"]["budget"], {"balanceYuan": 23.0, "capYuan": 100.0})
        self.assertNotIn("今日累计", journal_input["message"]["text"])

    def test_agent_prices_each_call_by_wire_model(self) -> None:
        session = Path(self.tmp.name) / "priced-session"
        agent = runtime_agent.Agent(session)
        agent.cfg["model"] = "gpt-6.1-sol"
        agent.cfg["pricing_per_token"] = None
        agent.meta["turn"] = 1
        agent.sending({"model": "gpt-5.6-luna"}, "input")
        agent.account(
            {
                "usage": {
                    "input_tokens": 100_000,
                    "input_tokens_details": {"cached_tokens": 0},
                    "output_tokens": 100_000,
                },
                "model": "deployment-gpt-5.6-luna-platform-global",
                "status": "completed",
            }
        )
        self.assertAlmostEqual(agent.meta["cost_usd"], 0.14, places=6)
        journal = (session / "log" / "journal.jsonl").read_text(encoding="utf-8").splitlines()
        record = json.loads(journal[-1])
        self.assertEqual(record["request_model"], "gpt-5.6-luna")
        self.assertAlmostEqual(record["cost_usd"], 0.14, places=6)

        agent.sending({"model": "gpt-6.1-sol"}, "input")
        agent.account(
            {
                "usage": {"input_tokens": 100_000, "output_tokens": 0},
                "status": "completed",
            }
        )
        self.assertAlmostEqual(agent.meta["cost_usd"], 0.34, places=6)

    def test_agent_trace_records_step_hints_inputs_and_results(self) -> None:
        class FakeProvider:
            def note(self, text):
                return {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": text}]}

            def user(self, parts):
                return {"type": "message", "role": "user", "content": parts}

            def tool_result(self, call_id, output):
                return {"type": "function_call_output", "call_id": call_id, "output": output}

        session = Path(self.tmp.name) / "step-trace"
        agent = runtime_agent.Agent(session)
        agent.provider = FakeProvider()
        agent.append_turn_prefix("[harness] turn prefix\n## Role")
        self.assertEqual(agent._step_hints, [])
        user = agent.provider.user([{"type": "input_text", "text": "hi"}])
        agent.append_step_input(user)
        agent.append_note("[harness] runtime hint")
        hint = agent._step_hints[0]
        agent._trace_step = 1
        body = {"model": "test-model", "input": [user, hint]}
        agent.sending(body, "input")
        number = agent._req
        agent._outcome(
            True,
            status="completed",
            usage={"input_tokens": 5},
            output=[{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "ok"}]}],
        )
        agent.append_tool_result("c1", "tool output")
        reader = calltrace.Reader(calltrace.trace_dir(session))
        record = reader.requests[number]
        self.assertEqual(record["step"], 1)
        self.assertEqual([reader.blobs[h] for h in record["inputs"]], [user])
        self.assertEqual([reader.blobs[h] for h in record["hints"]], [hint])
        self.assertEqual(reader.step_results(1), [("c1", "tool output")])

        agent._step_hints.append(hint)
        agent._step_inputs.append(user)
        agent.call_model = lambda: {"output": []}
        agent._model_call_for_step()
        self.assertEqual(agent._step_hints, [])
        self.assertEqual(agent._step_inputs, [])

    def test_disabled_compaction_fallback_uses_actual_token_usage(self) -> None:
        chat = self.create_chat("local", "viewer")
        cfg.write_config(
            self.home,
            {
                **cfg.read_config(self.home),
                "model": "gpt-6.1-sol",
                "context_window": 100000,
                "compaction": {
                    "enabled": False,
                    "threshold_tokens": None,
                    "reserve_tokens": 100,
                    "keep_recent_tokens": 0,
                },
            },
        )
        first = tool_step("bash", {"command": "printf ok"})
        first["usage"] = {"input_tokens": 99950, "output_tokens": 5}
        push_script(chat["id"], first, text_step("summary"), text_step("final reply"))
        self.router.receive_external("local", "viewer", peer="viewer", text="x" * 4000)
        self.wait(chat["id"])
        journal = cfg.session_dir(self.home, chat["id"]) / "log" / "journal.jsonl"
        records = [
            json.loads(line)
            for line in journal.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        compactions = [record for record in records if record.get("kind") == "compaction"]
        self.assertEqual(len(compactions), 1)
        self.assertEqual(compactions[0]["reason"], "fallback")
        self.assertGreaterEqual(compactions[0]["tokens_before"], 99950)
        ends = [event for event in events_of(self.home, chat["id"]) if event.get("kind") == "turn_end"]
        self.assertEqual(ends[-1]["summary"], "final reply")

    def test_disabled_compaction_persists_actual_usage_checkpoint(self) -> None:
        chat = self.create_chat("local", "viewer")
        cfg.write_config(
            self.home,
            {
                **cfg.read_config(self.home),
                "model": "gpt-6.1-sol",
                "context_window": 100000,
                "compaction": {
                    "enabled": False,
                    "threshold_tokens": None,
                    "reserve_tokens": 100,
                    "keep_recent_tokens": 0,
                },
            },
        )
        reply = text_step("done")
        reply["usage"] = {"input_tokens": 50000, "output_tokens": 5}
        push_script(chat["id"], reply)
        self.router.receive_external("local", "viewer", peer="viewer", text="hi")
        self.wait(chat["id"])
        meta = json.loads(
            (cfg.session_dir(self.home, chat["id"]) / ".state" / "meta.json").read_text(encoding="utf-8")
        )
        self.assertEqual(meta["last_context_tokens"], 50000)
        self.assertEqual(meta["compaction_usage"]["tokens"], 50000)
        # The request contained the turn prefix item plus the delivered user message.
        self.assertEqual(meta["compaction_usage"]["count"], 2)

    def test_configured_context_window_overflow_forces_compaction_and_retries(self) -> None:
        chat = self.create_chat("local", "viewer")
        cfg.write_config(
            self.home,
            {
                **cfg.read_config(self.home),
                "model": "gpt-6.1-sol",
                "context_window": 100000,
                "compaction": {
                    "enabled": False,
                    "threshold_tokens": None,
                    "reserve_tokens": 100,
                    "keep_recent_tokens": 0,
                },
            },
        )
        push_script(chat["id"], text_step("first reply"))
        self.router.receive_external("local", "viewer", peer="viewer", text="x" * 4000)
        self.wait(chat["id"])
        first = tool_step("bash", {"command": "printf ok"})
        first["usage"] = {"input_tokens": 100050, "output_tokens": 100}
        push_script(chat["id"], first, text_step("summary"), text_step("final reply"))
        self.router.receive_external("local", "viewer", peer="viewer", text="second message")
        self.wait(chat["id"])
        journal = cfg.session_dir(self.home, chat["id"]) / "log" / "journal.jsonl"
        records = [
            json.loads(line)
            for line in journal.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        compactions = [record for record in records if record.get("kind") == "compaction"]
        self.assertEqual(len(compactions), 1)
        self.assertEqual(compactions[0]["reason"], "overflow")
        self.assertGreaterEqual(compactions[0]["tokens_before"], 100050)
        ends = [event for event in events_of(self.home, chat["id"]) if event.get("kind") == "turn_end"]
        self.assertEqual(ends[-1]["status"], "replied")
        self.assertEqual(ends[-1]["summary"], "final reply")

    def test_context_over_window_errors_when_compaction_cannot_reduce(self) -> None:
        chat = self.create_chat("local", "viewer")
        cfg.write_config(
            self.home,
            {
                **cfg.read_config(self.home),
                "model": "gpt-6.1-sol",
                "context_window": 500,
                "compaction": {
                    "enabled": False,
                    "threshold_tokens": None,
                    "reserve_tokens": 100,
                    "keep_recent_tokens": 0,
                },
            },
        )
        push_script(chat["id"], text_step("should not be sent"))
        self.router.receive_external("local", "viewer", peer="viewer", text="x" * 4000)
        self.wait(chat["id"])
        ends = [event for event in events_of(self.home, chat["id"]) if event.get("kind") == "turn_end"]
        self.assertEqual(ends[-1]["status"], "context_full")
        self.assertIn("500", ends[-1]["summary"])

    def test_router_budget_wake_selects_one_idle_chat_by_priority(self) -> None:
        alpha = self.create_chat("local", "alpha")
        beta = self.create_chat("local", "beta")
        gamma = self.create_chat("local", "gamma")
        for offset, chat in enumerate((alpha, beta, gamma)):
            record = cfg.read_agent_record(self.home, chat["id"])
            record["created_at"] = 1000 + offset
            cfg.write_agent_record(self.home, record)
        cfg.write_config(
            self.home,
            {
                **cfg.read_config(self.home),
                "budget": {
                    "enabled": True,
                    "capYuan": 100,
                    "thresholdYuan": 80,
                    "intervalSeconds": 300,
                },
            },
        )
        for chat in (alpha, beta, gamma):
            push_script(chat["id"], text_step("noted wake"))
        state_path = self.home / "runtime" / "budget.json"
        base_ms = int(time.time() * 1000)
        now_ms = base_ms
        for index, expected in enumerate((alpha["id"], beta["id"], gamma["id"]), start=1):
            delivered = self.router.poll_once(now_ms=now_ms)
            self.wait(expected)
            self.assertEqual(len(delivered), 1)
            self.assertEqual(delivered[0]["agent"], expected)
            state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(state["lastTarget"], f"agent:{expected}")
            self.assertEqual(state["sentCount"], index)
            now_ms += 301_000

        # Least recently woken Chat is next, but pending work skips it.
        self.router._mailboxes.enqueue(
            alpha["id"],
            {
                "source": "channel:local:test-sender",
                "target": f"agent:{alpha['id']}",
                "delivery": "queue",
                "message": {"text": "hold"},
            },
        )
        push_script(beta["id"], text_step("noted wake again"))
        delivered = self.router.poll_once(now_ms=now_ms)
        self.wait(beta["id"])
        self.assertEqual(len(delivered), 1)
        self.assertEqual(delivered[0]["agent"], beta["id"])
        state = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(state["lastWakeAt"][f"agent:{alpha['id']}"], base_ms)
        self.assertEqual(state["lastWakeAt"][f"agent:{beta['id']}"], now_ms)
        self.assertEqual(state["lastWakeAt"][f"agent:{gamma['id']}"], base_ms + 602_000)
        self.assertEqual(state["sentCount"], 4)
        self.router.take_agent_pending(alpha["id"])

    def test_router_budget_wake_filters_recent_activity_and_skips_empty_round(self) -> None:
        alpha = self.create_chat("local", "alpha")
        beta = self.create_chat("local", "beta")
        cfg.write_config(
            self.home,
            {
                **cfg.read_config(self.home),
                "budget": {
                    "enabled": True,
                    "capYuan": 100,
                    "thresholdYuan": 80,
                    "intervalSeconds": 300,
                },
            },
        )
        now_ms = 1_000_000
        alpha_events = cfg.events_path(self.home, alpha["id"])
        alpha_events.parent.mkdir(parents=True, exist_ok=True)
        alpha_events.write_text(
            json.dumps({"ts": (now_ms - 10_000) / 1000.0, "kind": "turn_end"}) + "\n",
            encoding="utf-8",
        )
        push_script(beta["id"], text_step("noted wake"))
        delivered = self.router.poll_once(now_ms=now_ms)
        self.wait(beta["id"])
        self.assertEqual(len(delivered), 1)
        self.assertEqual(delivered[0]["agent"], beta["id"])

        state_path = self.home / "runtime" / "budget.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(state["lastSentAt"], now_ms)
        self.assertEqual(state["sentCount"], 1)

        # Both chats were active inside the 300s wake interval: the round is skipped.
        next_ms = now_ms + 301_000
        with open(alpha_events, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({"ts": (next_ms - 60_000) / 1000.0, "kind": "turn_end"}) + "\n")
        self.assertEqual(self.router.poll_once(now_ms=next_ms), [])
        state = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(state["lastSentAt"], now_ms)
        self.assertEqual(state["sentCount"], 1)

        # Once alpha has been idle for the full interval it is eligible again.
        later_ms = next_ms + 301_000
        push_script(alpha["id"], text_step("noted wake"))
        delivered = self.router.poll_once(now_ms=later_ms)
        self.wait(alpha["id"])
        self.assertEqual(len(delivered), 1)
        self.assertEqual(delivered[0]["agent"], alpha["id"])
        state = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(state["lastSentAt"], later_ms)
        self.assertEqual(state["sentCount"], 2)

    # ---- Plugins --------------------------------------------------------------------------------------------------- #
    # ---- Task creation / fork -------------------------------------------------------------------------------------- #
    def test_chat_can_merge_a_single_completed_task_via_model_tool(self) -> None:
        chat = self.create_chat()
        task = self.create_task(actor=f"agent:{chat['id']}")
        cfg.append_jsonl(cfg.events_path(self.home, task["id"]), {"ts": time.time() - 90000, "kind": "turn_end", "status": "replied"})
        session = cfg.session_dir(self.home, task["id"])
        cfg.write_text(cfg.transcript_path(self.home, task["id"]), "private task transcript")
        cfg.write_text(calltrace.trace_dir(session) / "requests.jsonl", "")
        def request_merge(agent):
            self.assertIn("merge", {tool["name"] for tool in agent.tools})
            return tool_step("merge", {"task_id": task["id"]})
        push_script(chat["id"], request_merge, text_step("archived"))
        self.router.enqueue_agent(chat["id"], {"source": "user", "message": {"text": "archive"}})
        self.assertTrue(self.router.worker_for(chat["id"]).wait_idle(10))
        result = next(json.loads(e["result"]) for e in events_of(self.home, chat["id"])
                      if e.get("kind") == "tool_end" and e.get("tool") == "merge")
        archive = Path(result["archive"])
        self.assertEqual({p.name for p in archive.iterdir()}, {"record.json", "events.jsonl", "trace"})
        self.assertFalse(cfg.agent_dir(self.home, task["id"]).exists())
        self.assertNotIn("private task transcript", (cfg.transcript_path(self.home, chat["id"])).read_text())
        view = viewertrace.build_view(self.home)
        lines = view["snapshot"]["state"]["lines"]
        self.assertNotIn(task["id"], lines)
        self.assertFalse(any(line_id.startswith("merged:") for line_id in lines))

    def test_chat_and_task_share_tools_but_only_chat_can_fork_or_merge(self) -> None:
        alice = self.create_chat("local", "alice")
        schemas = {}

        def capture_chat_tools(agent):
            schemas["chat"] = agent.tools
            return text_step("done")

        push_script(alice["id"], capture_chat_tools)
        self.router.enqueue_agent(alice["id"], {"source": "user", "message": {"text": "hello"}})
        self.wait(alice["id"])
        specs = {spec["name"]: spec for spec in schemas["chat"]}
        self.assertIn("merge", specs)
        self.assertIn("fork", specs)
        spec = specs["fork"]
        props = spec["parameters"]["properties"]
        self.assertEqual(spec["parameters"]["required"], ["steps_back", "title", "description"])
        self.assertEqual(props["steps_back"]["minimum"], 1)
        self.assertNotIn("skill", props)
        description = spec["description"]
        self.assertIn("Only Chat agents can call `fork`", description)
        self.assertIn("Task and other non-Chat agents cannot use this tool", description)
        self.assertIn("rejected with an error and creates nothing", description)
        self.assertIn("Plan and decompose the work first", description)
        self.assertIn("not started", description)
        self.assertIn("finds and loads relevant shared skills itself", description)
        for param in ("steps_back", "title", "description"):
            self.assertNotIn(param, description)
        steps_back_desc = props["steps_back"]["description"]
        for needle in (
            "1 = start of the current step",
            "before your current response",
            "Counts model steps",
            "may cross turns",
            "truncated",
            "later turns are dropped",
            "once per subtask in the same step",
            "steps_back=1",
            "same prefix",
        ):
            self.assertIn(needle, steps_back_desc)
        task_desc = props["description"]["description"]
        for needle in (
            "created but not started",
            "finds and loads relevant shared skills itself",
            "include every fact it needs to know here",
            "message tool afterwards",
        ):
            self.assertIn(needle, task_desc)
        self.assertIn("steps_back", runtime_agent.invalid_arguments("fork", {}) or "")
        for bad in (0, -1, True, "1", None):
            self.assertIn(
                "steps_back",
                runtime_agent.invalid_arguments("fork", {"steps_back": bad}) or "",
            )
        self.assertIn(
            "title",
            runtime_agent.invalid_arguments("fork", {"steps_back": 1, "title": 3, "description": "do"}) or "",
        )
        self.assertIn(
            "description",
            runtime_agent.invalid_arguments("fork", {"steps_back": 1, "title": "Subtask"}) or "",
        )
        self.assertIn(
            "description",
            runtime_agent.invalid_arguments(
                "fork", {"steps_back": 1, "title": "Subtask", "description": "  "}
            ) or "",
        )
        self.assertIsNone(
            runtime_agent.invalid_arguments(
                "fork", {"steps_back": 1, "title": "Subtask", "description": "Do the subtask"}
            )
        )

        with self.assertRaises(PermissionError):
            self.router.create_task("agent:nobody", title="Nope")
        task = self.create_task(actor=f"agent:{alice['id']}")
        self.assertEqual(task["kind"], "task")
        self.assertEqual(task["delegator"], f"agent:{alice['id']}")
        self.assertEqual(task["created_by"], f"agent:{alice['id']}")
        self.assertEqual(task["description"], "Handle invoices.")
        with self.assertRaises(PermissionError):
            self.router.create_task(f"agent:{task['id']}", title="Nested")
        for removed in ("branch_list", "branch_fork", "branch_switch", "branch_create"):
            self.assertFalse(hasattr(self.router, removed))

        # Creating a Task only writes its record/skill; it does not start a turn.
        self.assertEqual(events_of(self.home, task["id"]), [])

        def try_task_tools(agent):
            schemas["task"] = agent.tools
            return multi_tool_step(
                ("fork", {"steps_back": 1, "title": "Nested fork", "description": "nested"}),
                ("merge", {"task_id": task["id"]}),
            )

        seen = []
        push_script(
            task["id"],
            try_task_tools,
            capture_step(seen, "done"),
        )
        self.router.send(
            {
                "source": f"agent:{alice['id']}",
                "target": f"agent:{task['id']}",
                "message": {"text": "Try to fork from this Task."},
                "description": "start the task",
            }
        )
        self.wait(task["id"])
        self.assertEqual(schemas["task"], schemas["chat"])
        self.assertIn("only Chat agents can call fork", seen[0])
        self.assertIn("only Chat agents can call merge", seen[0])
        self.assertFalse(cfg.read_agent_record(self.home, task["id"]).get("archive_pending"))
        fork_events = [
            event
            for event in events_of(self.home, task["id"])
            if event.get("kind") == "tool_end" and event.get("tool") == "fork"
        ]
        self.assertEqual(len(fork_events), 1)
        self.assertEqual(fork_events[0]["result"], runtime_agent.FORK_CHAT_ONLY_ERROR)
        self.assertIn("only Chat agents can call fork", fork_events[0]["result"])
        self.assertIn("nothing was created", fork_events[0]["result"])
        tasks = [record for record in cfg.list_agent_records(self.home) if record.get("kind") == "task"]
        self.assertEqual(len(tasks), 1)

    def test_fork_creates_task_from_chat_context_and_strips_turn_context(self) -> None:
        alice = self.create_chat("local", "alice")
        source = f"agent:{alice['id']}"
        seen_first: list[str] = []

        def fork_step(agent):
            seen_first.append(json.dumps(agent.items, ensure_ascii=False))
            return tool_step(
                "fork",
                {"steps_back": 1, "title": "Billing subtask", "description": "Use invoice fact 42."},
            )

        push_script(
            alice["id"],
            tool_step(
                "message",
                {
                    "source": source,
                    "target": "channel:local:alice",
                    "message": {"text": "ack", "want": "ack"},
                    "description": "acknowledge the inbound request",
                },
            ),
            fork_step,
            text_step("delegated"),
        )
        self.router.receive_external(
            "local",
            "alice",
            message={"text": "TURN1 question about invoice 42"},
            attachment={"brief": "secret-attachment"},
            expect={"want": "ack"},
        )
        self.wait(alice["id"])
        self.wait_outbox("local", 1)
        self.assertEqual(len(seen_first), 1)
        self.assertIn("[harness] turn prefix", seen_first[0])
        self.assertIn("secret-attachment", seen_first[0])
        self.assertIn("expect from", seen_first[0])

        fork_events = [
            event
            for event in events_of(self.home, alice["id"])
            if event.get("kind") == "tool_end" and event.get("tool") == "fork"
        ]
        self.assertEqual(len(fork_events), 1)
        result = json.loads(fork_events[0]["result"])
        self.assertTrue(result["ok"])
        self.assertEqual(result["title"], "Billing subtask")
        self.assertEqual(result["steps_back"], 1)
        self.assertGreater(result["items"], 0)

        tasks = [record for record in cfg.list_agent_records(self.home) if record.get("kind") == "task"]
        self.assertEqual(len(tasks), 1)
        task = tasks[0]
        self.assertEqual(task["id"], result["id"])
        self.assertEqual(task["title"], "Billing subtask")
        self.assertEqual(task["delegator"], source)
        self.assertEqual(task["created_by"], source)
        self.assertIn("Use invoice fact 42.", task["description"])

        # Fork only creates the Task; it does not deliver a message or start a turn.
        self.assertEqual(events_of(self.home, task["id"]), [])
        self.assertEqual(self.router.pending_agent_count(task["id"]), 0)

        task_session = cfg.session_dir(self.home, task["id"])
        snapshot = json.loads((cfg.transcript_path(self.home, task_session.parent.name)).read_text(encoding="utf-8"))["items"]
        snapshot_text = json.dumps(snapshot, ensure_ascii=False)
        self.assertIn("TURN1 question about invoice 42", snapshot_text)
        self.assertIn("acknowledge the inbound request", snapshot_text)
        self.assertNotIn("secret-attachment", snapshot_text)
        self.assertNotIn("visible only during this turn", snapshot_text)
        self.assertNotIn("expect from", snapshot_text)
        self.assertNotIn("[harness] ", snapshot_text)
        self.assertNotIn("You are Chat", snapshot_text)
        meta = json.loads((task_session / ".state" / "meta.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["turn"], 0)
        self.assertEqual(meta["status"], "idle")

        # The Chat sends the subtask facts with the existing message tool; that starts the Task.
        task_seen: list[str] = []

        def task_step(agent):
            task_seen.append(json.dumps(agent.items, ensure_ascii=False))
            return text_step("task finished")

        push_script(task["id"], task_step)
        self.router.send(
            {
                "source": source,
                "target": f"agent:{task['id']}",
                "message": {"text": "Handle invoice 42 from TURN1."},
                "description": "start the billing subtask",
            }
        )
        self.wait(task["id"])
        self.assertEqual(len(task_seen), 1)
        self.assertIn("You are Task", task_seen[0])
        self.assertNotIn("## Your skill", task_seen[0])
        self.assertNotIn("Use invoice fact 42.", task_seen[0])
        self.assertIn("TURN1 question about invoice 42", task_seen[0])
        self.assertIn("Handle invoice 42 from TURN1.", task_seen[0])
        self.assertNotIn("You are Chat", task_seen[0])
        self.assertNotIn("secret-attachment", task_seen[0])
        task_text = transcript_text(self.home, task_session)
        self.assertIn("task finished", task_text)
        self.assertIn("Handle invoice 42 from TURN1.", task_text)

    def test_fork_multiple_tasks_in_one_step_share_branch_point(self) -> None:
        alice = self.create_chat("local", "alice")
        push_script(
            alice["id"],
            multi_tool_step(
                (
                    "fork",
                    {
                        "steps_back": 1,
                        "title": "Part A",
                        "description": "Do A.",
                    },
                ),
                (
                    "fork",
                    {
                        "steps_back": 1,
                        "title": "Part B",
                        "description": "Do B.",
                    },
                ),
            ),
            text_step("forked both"),
        )
        self.router.receive_external("local", "alice", message={"text": "Please plan A and B"})
        self.wait(alice["id"])
        tasks = [record for record in cfg.list_agent_records(self.home) if record.get("kind") == "task"]
        self.assertEqual({task["title"] for task in tasks}, {"Part A", "Part B"})
        snapshots: dict[str, list] = {}
        for task in tasks:
            task_session = cfg.session_dir(self.home, task["id"])
            items = json.loads((cfg.transcript_path(self.home, task_session.parent.name)).read_text(encoding="utf-8"))["items"]
            snapshots[task["title"]] = items
            text = json.dumps(items, ensure_ascii=False)
            self.assertIn("Please plan A and B", text)
            self.assertNotIn("[harness] ", text)
            self.assertNotIn("You are Chat", text)
            meta = json.loads((task_session / ".state" / "meta.json").read_text(encoding="utf-8"))
            self.assertEqual(meta["turn"], 0)
        self.assertEqual(snapshots["Part A"], snapshots["Part B"])
        fork_events = [
            event
            for event in events_of(self.home, alice["id"])
            if event.get("kind") == "tool_end" and event.get("tool") == "fork"
        ]
        self.assertEqual(len(fork_events), 2)
        for event in fork_events:
            self.assertTrue(json.loads(event["result"])["ok"])
        skills = {
            task["title"]: task["description"]
            for task in tasks
        }
        self.assertIn("Do A.", skills["Part A"])
        self.assertIn("Do B.", skills["Part B"])

    def test_fork_steps_back_crosses_turns_and_exceeding_history_errors(self) -> None:
        alice = self.create_chat("local", "alice")
        # Turn 1: one model step, starting with the first question and ending with the first answer.
        push_script(alice["id"], text_step("first answer"))
        self.router.receive_external("local", "alice", message={"text": "first question"})
        self.wait(alice["id"])
        session = cfg.session_dir(self.home, alice["id"])
        first_text = transcript_text(self.home, session)
        self.assertIn("first question", first_text)
        self.assertIn("first answer", first_text)

        # Turn 2: step 1 runs a tool, step 2 forks from the current step, the previous turn's step,
        # and the first turn's step, then one extra step_back beyond all history errors.
        def fork_step(agent):
            return multi_tool_step(
                (
                    "fork",
                    {
                        "steps_back": 2,
                        "title": "From turn 2 step 1",
                        "description": "From turn 2",
                    },
                ),
                (
                    "fork",
                    {
                        "steps_back": 3,
                        "title": "From turn 1 step 1",
                        "description": "From turn 1",
                    },
                ),
                (
                    "fork",
                    {
                        "steps_back": 4,
                        "title": "Too far",
                        "description": "Too far",
                    },
                ),
            )

        push_script(
            alice["id"],
            tool_step("bash", {"command": "printf cross-turn-tool-output"}),
            fork_step,
            text_step("second answer"),
        )
        self.router.receive_external("local", "alice", message={"text": "second question"})
        self.wait(alice["id"])
        second_text = transcript_text(self.home, session)
        self.assertIn("cross-turn-tool-output", second_text)
        self.assertIn("second answer", second_text)

        tasks = {record["title"]: record for record in cfg.list_agent_records(self.home) if record.get("kind") == "task"}
        self.assertEqual(set(tasks), {"From turn 2 step 1", "From turn 1 step 1"})
        early_session = cfg.session_dir(self.home, tasks["From turn 2 step 1"]["id"])
        early_snapshot = json.dumps(
            json.loads((cfg.transcript_path(self.home, early_session.parent.name)).read_text(encoding="utf-8"))["items"],
            ensure_ascii=False,
        )
        self.assertIn("first question", early_snapshot)
        self.assertIn("first answer", early_snapshot)
        self.assertIn("second question", early_snapshot)
        self.assertNotIn("cross-turn-tool-output", early_snapshot)
        self.assertNotIn("second answer", early_snapshot)
        self.assertNotIn("[harness] ", early_snapshot)
        self.assertNotIn("You are Chat", early_snapshot)

        first_session = cfg.session_dir(self.home, tasks["From turn 1 step 1"]["id"])
        first_snapshot = json.dumps(
            json.loads((cfg.transcript_path(self.home, first_session.parent.name)).read_text(encoding="utf-8"))["items"],
            ensure_ascii=False,
        )
        self.assertIn("first question", first_snapshot)
        self.assertNotIn("first answer", first_snapshot)
        self.assertNotIn("second question", first_snapshot)
        self.assertNotIn("cross-turn-tool-output", first_snapshot)

        fork_events = [
            event
            for event in events_of(self.home, alice["id"])
            if event.get("kind") == "tool_end" and event.get("tool") == "fork"
        ]
        results = [
            json.loads(event["result"]) if event["result"].startswith("{") else None
            for event in fork_events
        ]
        self.assertEqual(len(results), 3)
        self.assertEqual([result.get("ok") if result else None for result in results], [True, True, None])
        self.assertIn("exceeds", fork_events[2]["result"])
        self.assertIn("nothing was created", fork_events[2]["result"])

    # ---- attachment / expect ------------------------------------------------------------------------------------------ #
    def test_message_tool_expect_gate_and_attachment_cleanup(self) -> None:
        bob = self.create_chat("local", "bob")
        source = f"agent:{bob['id']}"
        seen: list[list[str]] = []

        def inspect(agent):
            seen.append([runtime_agent.item_text(item) for item in agent.items])
            return text_step("thinking without replying")

        push_script(
            bob["id"],
            inspect,
            tool_step(
                "message",
                {
                    "source": source,
                    "target": "channel:local:bob",
                    "message": {"text": "the answer"},
                    "description": "test message",
                },
            ),
            text_step("done"),
        )
        self.router.receive_external(
            "local",
            "bob",
            message={"text": "question"},
            attachment={"mood": "only-this-turn"},
            expect={"want": "the answer"},
        )
        self.wait(bob["id"])
        outbox = self.wait_outbox("local", 1)
        self.assertEqual(len(outbox), 1)
        self.assertEqual(outbox[0]["message"], {"text": "the answer"})
        self.assertFalse(outbox[0].get("auto"))
        question_items = [text for text in seen[0] if "question" in text]
        self.assertEqual(len(question_items), 1)
        self.assertIn("only-this-turn", question_items[0])
        self.assertIn("expect from", question_items[0])
        transcript = transcript_text(self.home, cfg.session_dir(self.home, bob["id"]))
        self.assertIn("question", transcript)
        self.assertNotIn("only-this-turn", transcript)
        self.assertNotIn("visible only during this turn", transcript)
        self.assertNotIn("expect from", transcript)
        self.assertNotIn("have not replied to these expectations", transcript)
        events = events_of(self.home, bob["id"])
        self.assertTrue(any(e.get("kind") == "expect_gate" for e in events))

    def test_turn_scoped_harness_notes_are_visible_then_folded(self) -> None:
        alice = self.create_chat("local", "alice")
        seen: list[str] = []

        def inspect_and_reply(agent: ScriptedAgent) -> dict:
            seen.append(json.dumps(agent.items, ensure_ascii=False))
            return text_step("final answer")

        push_script(
            alice["id"],
            tool_step("bash", {"command": "printf tool-output"}),
            inspect_and_reply,
        )
        self.router.send(
            {
                "source": "channel:local:test-sender",
                "target": f"agent:{alice['id']}",
                "message": {"text": "do work"},
                "attachment": {"brief": "attachment-only-brief"},
                "description": "test message",
            }
        )
        self.wait(alice["id"])
        self.assertEqual(len(seen), 1)
        self.assertIn("[harness] turn", seen[0])
        self.assertIn("min elapsed", seen[0])
        self.assertIn("[attachment from channel:local:test-sender", seen[0])
        self.assertIn("attachment-only-brief", seen[0])
        transcript = transcript_text(self.home, cfg.session_dir(self.home, alice["id"]))
        self.assertNotIn("[harness] turn", transcript)
        self.assertNotIn("min elapsed", transcript)
        self.assertNotIn("attachment-only-brief", transcript)
        self.assertIn("tool-output", transcript)
        self.assertIn("final answer", transcript)

    def test_bash_tool_max_chars_limits_returned_output(self) -> None:
        bash = next(tool for tool in runtime_agent.tool_specs() if tool["name"] == "bash")
        spec = bash["parameters"]["properties"]["max_chars"]
        self.assertEqual(spec["type"], "integer")
        self.assertEqual(spec["default"], 4096)
        for needle in ("4096", "context window", "finer-grained", "avoid raising this limit"):
            self.assertIn(needle, spec["description"])
        self.assertIsNone(runtime_agent.invalid_arguments("bash", {"command": "true", "max_chars": 100}))
        for bad in (0, -1, True, 1.5, "many", float("inf")):
            self.assertIn(
                "max_chars",
                runtime_agent.invalid_arguments("bash", {"command": "true", "max_chars": bad}) or "",
            )

        chat = self.create_chat("local", "alice")
        command = "python3 -c \"print('x' * 5000)\""
        push_script(
            chat["id"],
            tool_step("bash", {"command": command}),
            tool_step("bash", {"command": command, "max_chars": 200}),
            text_step("final answer"),
        )
        self.router.send(
            {
                "source": "channel:local:test-sender",
                "target": f"agent:{chat['id']}",
                "message": {"text": "do work"},
                "description": "test message",
            }
        )
        self.wait(chat["id"])
        items = json.loads(transcript_text(self.home, cfg.session_dir(self.home, chat["id"])))["items"]
        outputs = [item["output"] for item in items if item.get("type") == "function_call_output"]
        self.assertEqual(len(outputs), 2)
        self.assertIn("x" * 2048 + "\n…[905 chars truncated", outputs[0])
        self.assertIn("full output:", outputs[0])
        self.assertIn("x" * 100 + "\n…[4801 chars truncated", outputs[1])
        self.assertIn("full output:", outputs[1])

    def test_status_line_suggests_compaction_over_half_of_window(self) -> None:
        chat = self.create_chat("local", "alice")
        seen: list[str] = []

        def inspect_and_reply(agent: ScriptedAgent) -> dict:
            seen.append(json.dumps(agent.items, ensure_ascii=False))
            return text_step("final answer")

        cfg.write_config(
            self.home,
            {**cfg.read_config(self.home), "context_window": 100_000},
        )
        over = tool_step("bash", {"command": "printf tool-output"})
        over["usage"]["input_tokens"] = 50_001
        push_script(chat["id"], over, inspect_and_reply)
        self.router.send(
            {
                "source": "channel:local:test-sender",
                "target": f"agent:{chat['id']}",
                "message": {"text": "do work"},
                "description": "test message",
            }
        )
        self.wait(chat["id"])
        self.assertEqual(len(seen), 1)
        self.assertIn("more than 50% of the context window is used", seen[0])
        self.assertIn("before continuing to avoid exhausting it", seen[0])

        seen.clear()
        cfg.write_config(
            self.home,
            {**cfg.read_config(self.home), "context_window": 100_000},
        )
        under = tool_step("bash", {"command": "printf tool-output"})
        under["usage"]["input_tokens"] = 50_000
        push_script(chat["id"], under, inspect_and_reply)
        self.router.send(
            {
                "source": "channel:local:test-sender",
                "target": f"agent:{chat['id']}",
                "message": {"text": "do more work"},
                "description": "test message",
            }
        )
        self.wait(chat["id"])
        self.assertEqual(len(seen), 1)
        self.assertNotIn("more than 50% of the context window is used", seen[0])

        seen.clear()
        cfg.write_config(
            self.home,
            {**cfg.read_config(self.home), "context_window": 100_000, "context_warning_percent": 80},
        )
        below_custom = tool_step("bash", {"command": "printf tool-output"})
        below_custom["usage"]["input_tokens"] = 50_001
        push_script(chat["id"], below_custom, inspect_and_reply)
        self.router.send(
            {
                "source": "channel:local:test-sender",
                "target": f"agent:{chat['id']}",
                "message": {"text": "do custom work"},
                "description": "test message",
            }
        )
        self.wait(chat["id"])
        self.assertEqual(len(seen), 1)
        self.assertNotIn("of the context window is used", seen[0])

        seen.clear()
        cfg.write_config(
            self.home,
            {**cfg.read_config(self.home), "context_window": 100_000, "context_warning_percent": 80},
        )
        over_custom = tool_step("bash", {"command": "printf tool-output"})
        over_custom["usage"]["input_tokens"] = 80_001
        push_script(chat["id"], over_custom, inspect_and_reply)
        self.router.send(
            {
                "source": "channel:local:test-sender",
                "target": f"agent:{chat['id']}",
                "message": {"text": "do custom work over"},
                "description": "test message",
            }
        )
        self.wait(chat["id"])
        self.assertEqual(len(seen), 1)
        self.assertIn("more than 80% of the context window is used", seen[0])

    def test_turn_end_folds_ephemeral_items_after_transcript_reload(self) -> None:
        alice = self.create_chat("local", "alice")
        path = cfg.transcript_path(self.home, alice["id"])
        reformat = (
            "python3 - <<'PY'\n"
            "import json\n"
            f"p = {json.dumps(str(path))}\n"
            "with open(p, encoding='utf-8') as f:\n"
            "    data = json.load(f)\n"
            "with open(p, 'w', encoding='utf-8') as f:\n"
            "    json.dump(data, f, ensure_ascii=False, indent=4)\n"
            "PY"
        )
        push_script(
            alice["id"],
            tool_step("bash", {"command": reformat}),
            tool_step("bash", {"command": reformat}),
            text_step("final answer"),
        )
        self.router.send(
            {
                "source": "channel:local:test-sender",
                "target": f"agent:{alice['id']}",
                "message": {"text": "do work"},
                "attachment": {"brief": "attachment-only-brief"},
                "description": "test message",
            }
        )
        self.wait(alice["id"])
        transcript = transcript_text(self.home, cfg.session_dir(self.home, alice["id"]))
        self.assertNotIn("[harness] turn", transcript)
        self.assertNotIn("loaded your edited transcript.json", transcript)
        self.assertNotIn("attachment-only-brief", transcript)
        self.assertNotIn("visible only during this turn", transcript)
        self.assertIn("do work", transcript)
        self.assertIn("final answer", transcript)

    def test_transcript_edit_restores_turn_prefix_in_current_turn(self) -> None:
        alice = self.create_chat("local", "alice")
        path = cfg.transcript_path(self.home, alice["id"])
        compact = (
            "python3 - <<'PY'\n"
            "import json\n"
            f"p = {json.dumps(str(path))}\n"
            "items = [{'type': 'message', 'role': 'user', "
            "'content': [{'type': 'input_text', 'text': 'compact summary'}]}]\n"
            "with open(p, 'w', encoding='utf-8') as f:\n"
            "    json.dump({'items': items}, f, ensure_ascii=False)\n"
            "PY"
        )
        seen: list[str] = []

        def inspect_and_reply(agent):
            seen.append(json.dumps(agent.items, ensure_ascii=False))
            return text_step("final answer")

        push_script(
            alice["id"],
            tool_step("bash", {"command": compact}),
            inspect_and_reply,
        )
        self.router.send(
            {
                "source": "channel:local:test-sender",
                "target": f"agent:{alice['id']}",
                "message": {"text": "do work"},
                "description": "test message",
            }
        )
        self.wait(alice["id"])
        self.assertEqual(len(seen), 1)
        self.assertIn("compact summary", seen[0])
        self.assertIn("[harness] turn prefix", seen[0])
        transcript = transcript_text(self.home, cfg.session_dir(self.home, alice["id"]))
        self.assertIn("compact summary", transcript)
        self.assertNotIn("[harness] turn prefix", transcript)

    def test_turn_exception_still_folds_ephemeral_items(self) -> None:
        bob = self.create_chat("local", "bob")

        def boom(_agent):
            raise RuntimeError("scripted failure")

        push_script(bob["id"], tool_step("bash", {"command": "printf ok"}), boom, text_step("recovered"))
        self.router.send(
            {
                "source": "channel:local:test-sender",
                "target": f"agent:{bob['id']}",
                "message": {"text": "initial question"},
                "attachment": {"brief": "ephemeral-brief"},
                "expect": {"want": "reply"},
                "description": "test message",
            }
        )
        self.wait(bob["id"])
        transcript = transcript_text(self.home, cfg.session_dir(self.home, bob["id"]))
        self.assertIn("initial question", transcript)
        self.assertNotIn("[harness] turn", transcript)
        self.assertNotIn("ephemeral-brief", transcript)
        self.assertNotIn("visible only during this turn", transcript)
        self.assertNotIn("expect from", transcript)
        events = events_of(self.home, bob["id"])
        self.assertTrue(any(e.get("kind") == "error" and "scripted failure" in e.get("error", "") for e in events))
        self.router.send(
            {
                "source": "channel:local:test-sender",
                "target": f"agent:{bob['id']}",
                "message": {"text": "second question"},
                "description": "test message",
            }
        )
        self.wait(bob["id"])
        transcript = transcript_text(self.home, cfg.session_dir(self.home, bob["id"]))
        self.assertIn("second question", transcript)
        self.assertIn("recovered", transcript)
        self.assertNotIn("[harness] turn", transcript)
        self.assertNotIn("ephemeral-brief", transcript)

    def test_resume_drops_stale_turn_ephemeral_items(self) -> None:
        alice = self.create_chat("local", "alice")
        session = cfg.session_dir(self.home, alice["id"])
        session.mkdir(parents=True, exist_ok=True)
        cfg.write_json(session / ".state" / "meta.json", {"turn": 1, "status": "idle"})
        cfg.write_json(
            cfg.transcript_path(self.home, alice["id"]),
            {
                "items": [
                    {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "kept history"}],
                    },
                    {
                        "type": "message",
                        "role": "developer",
                        "content": [{"type": "input_text", "text": "[harness] turn 7 | context 1 tokens"}],
                    },
                    {
                        "type": "message",
                        "role": "user",
                        "content": [
                            {
                                "type": "input_text",
                                "text": "[attachment from channel:local:test-sender - visible only during this turn]\n{}",
                            }
                        ],
                    },
                    {
                        "type": "message",
                        "role": "user",
                        "content": [
                            {
                                "type": "input_text",
                                "text": "[expect from channel:local:test-sender - reply to this source with the message tool before ending this turn]\n{}",
                            }
                        ],
                    },
                    {
                        "type": "message",
                        "role": "user",
                        "content": [
                            {
                                "type": "input_text",
                                "text": (
                                    "[message] source: channel:local:test-sender\n"
                                    "target: agent:" + alice["id"] + "\n"
                                    "message:\n{\n  \"text\": \"stale question\"\n}\n\n"
                                    "[attachment from channel:local:test-sender - visible only during this turn]\n{}\n\n"
                                    "[expect from channel:local:test-sender - reply to this source with the message tool before ending this turn]\n{}"
                                ),
                            }
                        ],
                    },
                ]
            },
        )
        push_script(alice["id"], text_step("fresh answer"))
        self.router.send(
            {
                "source": "channel:local:test-sender",
                "target": f"agent:{alice['id']}",
                "message": {"text": "new question"},
                "description": "test message",
            }
        )
        self.wait(alice["id"])
        transcript = transcript_text(self.home, session)
        self.assertIn("kept history", transcript)
        self.assertIn("stale question", transcript)
        self.assertIn("new question", transcript)
        self.assertIn("fresh answer", transcript)
        self.assertNotIn("[harness] turn 7", transcript)
        self.assertNotIn("[attachment from", transcript)
        self.assertNotIn("[expect from", transcript)

    # ---- async channel send queue / timeout / failure notices ----------------------------------------------------- #
    def test_channel_async_send_serial_timeout_and_failure_notices(self) -> None:
        sender = self.create_chat("local", "sender")
        source = f"agent:{sender['id']}"
        seen: list[str] = []
        push_script(sender["id"], capture_step(seen, "got timeout"), capture_step(seen, "got failure"))
        started = time.time()
        result = self.router.send(
            {
                "source": source,
                "target": "channel:qq:target:bob",
                "message": {"text": "one"},
                "description": "first send",
            }
        )
        self.assertLess(time.time() - started, 0.5)
        self.assertTrue(result.get("queued"))
        self.assertEqual(result.get("delivered"), "channel")
        second = self.router.send(
            {
                "source": source,
                "target": "channel:qq:target:bob",
                "message": {"text": "two"},
                "description": "second send",
            }
        )
        slow = self.router.send(
            {
                "source": source,
                "target": "channel:qq:target:bob",
                "message": {"text": "slow"},
                "timeout_s": 0.05,
                "description": "slow send",
            }
        )
        broken = self.router.send(
            {
                "source": source,
                "target": "channel:qq:target:bob",
                "message": {"text": "boom"},
                "description": "broken send",
            }
        )
        job1 = self.router.channel_take_ready("qq", "target")
        self.assertEqual(job1["id"], result["id"])
        self.assertEqual(job1["message"], {"text": "one"})
        self.assertEqual(job1["peer"], "bob")
        self.assertEqual(job1["source"], source)
        self.assertEqual(job1["target"], "channel:qq:target:bob")
        self.assertEqual(self.router.channel_send_result(job1["id"], "ok"), {"updated": True, "id": job1["id"], "stage": "removed"})
        job2 = self.router.channel_take_ready("qq", "target")
        self.assertEqual(job2["id"], second["id"])
        self.assertEqual(job2["message"], {"text": "two"})
        self.assertEqual(self.router.channel_send_result(job2["id"], "ok")["stage"], "removed")
        slow_job = self.router.channel_take_ready("qq", "target")
        if slow_job is not None:
            self.assertEqual(slow_job["id"], slow["id"])
        self.wait_until(
            lambda: len(seen) >= 1,
            timeout=10,
            message="channel timeout notice was not delivered",
        )
        self.wait(sender["id"])
        self.assertIn("[harness] Channel message to channel:qq:target:bob timed out", seen[0])
        self.assertIn("status=timeout", seen[0])
        self.assertIn("timeout=0.05s", seen[0])
        self.assertIn("description=slow send", seen[0])
        self.assertIn("error=message timed out after 0.05s", seen[0])
        broken_job = self.router.channel_take_ready("qq", "target")
        self.assertEqual(broken_job["id"], broken["id"])
        self.assertEqual(
            self.router.channel_send_result(
                broken_job["id"], "failed", error="boom", exit_code=3
            )["stage"],
            "removed",
        )
        self.wait_until(
            lambda: len(seen) >= 2,
            timeout=10,
            message="channel failure notice was not delivered",
        )
        self.wait(sender["id"])
        self.assertIn("[harness] Channel message to channel:qq:target:bob failed", seen[1])
        self.assertIn("status=failed", seen[1])
        self.assertIn("description=broken send", seen[1])
        self.assertIn("exit_code=3", seen[1])
        self.assertIn("error=boom", seen[1])
        transcript = transcript_text(self.home, cfg.session_dir(self.home, sender["id"]))
        self.assertNotIn("Channel message to channel:qq:target:bob", transcript)
        self.assertNotIn("slow send", transcript)
        self.assertNotIn("broken send", transcript)
        self.assertEqual(self.router.pending_agent_count(sender["id"]), 0)
        self.assertEqual(self.pending_requests(), [])
        self.assertEqual(self.router.channel_send_result(job1["id"], "ok")["updated"], False)

    def test_channel_timeout_fields_optional_no_reminder_schedule(self) -> None:
        target = self.create_chat("local", "notimeouttarget")
        sender = self.create_chat("local", "notimeoutsender")
        source = f"agent:{sender['id']}"
        result = self.router.send(
            {
                "source": source,
                "target": "channel:local:notimeouttarget:bob",
                "message": {"text": "no timeout ping"},
                "description": "no timeout ping",
            }
        )
        self.assertTrue(result.get("queued"))
        self.wait_outbox("local", 1)
        self.wait_until(
            lambda: self.pending_requests() == [],
            message="channel send without timeout should remove its pending entry after success",
        )
        self.assertEqual(
            [e for e in events_of(self.home, sender["id"]) if e.get("kind") == "turn_start"], []
        )
        self.router.send(
            {
                "source": source,
                "target": "channel:local:notimeouttarget:bob",
                "message": {"text": "ping2"},
                "expect": {},
                "timeout_s": 5,
                "description": "empty channel expect",
            }
        )
        self.wait_until(
            lambda: len(self.pending_requests()) == 1
            and self.pending_requests()[0].get("stage") == "sent",
            message="timed channel send did not reach sent",
        )
        entry = self.pending_requests()[0]
        self.assertEqual(entry["kind"], "channel")
        self.assertEqual(entry["stage"], "sent")
        self.assertEqual(entry["timeout_s"], 5)
        self.assertIsNotNone(entry.get("deadline_at"))
        self.assertIsNone(entry.get("expect"))
        push_script(target["id"], text_step("inbound"))
        matched = self.router.receive_external(
            "local", "notimeouttarget", peer="bob", message={"text": "pong"}
        )
        self.assertIn("matched_expects", matched)
        self.wait(target["id"])
        self.assertEqual(self.pending_requests(), [])
        self.assertEqual(
            [e for e in events_of(self.home, sender["id"]) if e.get("kind") == "turn_start"], []
        )

    def test_channel_expect_match_raw_inbound_and_timeout(self) -> None:
        target = self.create_chat("local", "target")
        sender = self.create_chat("local", "expectsender")
        source = f"agent:{sender['id']}"
        self.router.send(
            {
                "source": source,
                "target": "channel:local:target:bob",
                "message": {"text": "ping"},
                "timeout_s": 5,
                "description": "await pong",
            }
        )
        self.wait_until(
            lambda: len(self.pending_requests()) == 1
            and self.pending_requests()[0].get("stage") == "sent",
            message="channel send did not reach sent",
        )
        requests = self.pending_requests()
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0]["stage"], "sent")
        raw = {"text": "pong", "raw_extra": {"n": 1}, "spaced": "  keep  "}
        push_script(target["id"], text_step("inbound handled"))
        result = self.router.receive_external("local", "target", peer="bob", message=raw)
        self.assertEqual(result["chat"], target["id"])
        self.assertIn("matched_expects", result)
        self.wait(target["id"])
        inbound_inputs = [
            event["inputs"][0]["message"]
            for event in events_of(self.home, target["id"])
            if event.get("kind") == "turn_start"
        ]
        self.assertEqual(inbound_inputs[-1], raw)
        self.assertEqual(self.pending_requests(), [])
        self.assertEqual(
            [e for e in events_of(self.home, sender["id"]) if e.get("kind") == "turn_start"],
            [],
        )

        seen: list[str] = []
        push_script(sender["id"], capture_step(seen, "expect timeout ack"))
        self.router.send(
            {
                "source": source,
                "target": "channel:local:target:bob",
                "message": {"text": "ping again"},
                "timeout_s": 0.3,
                "description": "await answer",
            }
        )
        self.wait_until(
            lambda: len(seen) >= 1,
            timeout=8,
            message="timeout notice was not delivered",
        )
        self.wait(sender["id"])
        self.assertIn("[harness] Channel message to channel:local:target:bob timed out", seen[0])
        self.assertIn("status=timeout", seen[0])
        self.assertIn("timeout=0.3s", seen[0])
        self.assertIn("description=await answer", seen[0])
        self.assertIn("error=message timed out after 0.3s", seen[0])
        self.assertEqual(self.pending_requests(), [])

    def test_channel_expect_match_unbound_notifies_sender(self) -> None:
        sender = self.create_chat("local", "unboundsender")
        source = f"agent:{sender['id']}"
        push_script(sender["id"], text_step("unbound match ack"))
        self.router.send(
            {
                "source": source,
                "target": "channel:qq:unbound:bob",
                "message": {"text": "hello"},
                "timeout_s": 5,
                "description": "unbound wait",
            }
        )
        job = self.router.channel_take_ready("qq", "unbound")
        self.router.channel_send_result(job["id"], "ok")
        self.wait_until(
            lambda: len(self.pending_requests()) == 1
            and self.pending_requests()[0].get("stage") == "sent",
            message="unbound channel send did not reach sent",
        )
        result = self.router.receive_external("qq", "unbound", peer="bob", message={"text": "reply"})
        self.assertTrue(result.get("matched"))
        self.wait(sender["id"])
        notice = [
            event["inputs"][0]["message"]
            for event in events_of(self.home, sender["id"])
            if event.get("kind") == "turn_start"
        ][-1]
        self.assertEqual(notice["type"], "expect_matched")
        self.assertEqual(notice["status"], "matched")
        self.assertEqual(notice["description"], "unbound wait")
        self.assertEqual(notice["message"], {"text": "reply"})

    def test_channel_reply_from_different_peer_does_not_match(self) -> None:
        target = self.create_chat("local", "expectfail")
        sender = self.create_chat("local", "expectfailsender")
        source = f"agent:{sender['id']}"
        push_script(target["id"], text_step("other peer handled"), text_step("same peer handled"))
        self.router.send(
            {
                "source": source,
                "target": "channel:local:expectfail:bob",
                "message": {"text": "hello"},
                "timeout_s": 5,
                "description": "wait for bob",
            }
        )
        self.wait_until(
            lambda: len(self.pending_requests()) == 1
            and self.pending_requests()[0].get("stage") == "sent",
            message="channel send did not reach sent",
        )
        result = self.router.receive_external(
            "local", "expectfail", peer="alice", message={"text": "wrong peer"}
        )
        self.assertEqual(result["chat"], target["id"])
        self.assertNotIn("matched_expects", result)
        self.wait(target["id"])
        self.assertEqual(len(self.pending_requests()), 1)
        result = self.router.receive_external(
            "local", "expectfail", peer="bob", message={"text": "from bob"}
        )
        self.assertEqual(result["chat"], target["id"])
        self.assertIn("matched_expects", result)
        self.wait(target["id"])
        self.assertEqual(self.pending_requests(), [])
        self.assertEqual(
            [e for e in events_of(self.home, sender["id"]) if e.get("kind") == "turn_start"],
            [],
        )

    def test_channel_restart_recovery_send_notice_and_pending_expect(self) -> None:
        sender = self.create_chat("local", "recoversender")
        source = f"agent:{sender['id']}"
        seen: list[str] = []
        push_script(sender["id"], capture_step(seen, "recovered send ack"), text_step("restored expect ack"))
        sent = self.router.send(
            {
                "source": source,
                "target": "channel:qq:recover:bob",
                "message": {"text": "in flight"},
                "timeout_s": 30,
                "description": "in flight",
            }
        )
        started_job = self.router.channel_take_ready("qq", "recover")
        self.assertEqual(started_job["id"], sent["id"])
        self.assertEqual(self.pending_requests()[0]["stage"], "sending")
        self.assertTrue(self.pending_requests()[0].get("started_at"))
        self.router.close()
        new_router = Router(self.home, url="http://127.0.0.1:0", agent_factory=factory)
        self.router = new_router
        new_router.start()
        self.wait_until(
            lambda: len(seen) >= 1,
            timeout=8,
            message="restart recovery notice was not delivered",
        )
        self.wait(sender["id"])
        self.assertIn("[harness] Channel message to channel:qq:recover:bob failed", seen[0])
        self.assertIn("status=unknown", seen[0])
        self.assertIn("timeout=30s", seen[0])
        self.assertIn("description=in flight", seen[0])
        self.assertIn("delivery is unknown", seen[0])
        self.assertEqual(self.pending_requests(), [])

        restored_send = self.router.send(
            {
                "source": source,
                "target": "channel:qq:recover2:bob",
                "message": {"text": "persist me"},
                "timeout_s": 5,
                "description": "persist me",
            }
        )
        persisted_job = self.router.channel_take_ready("qq", "recover2")
        self.assertEqual(persisted_job["id"], restored_send["id"])
        self.assertEqual(
            self.router.channel_send_result(persisted_job["id"], "ok", message_id="m-2")["stage"],
            "sent",
        )
        self.assertEqual(len(self.pending_requests()), 1)
        self.assertEqual(self.pending_requests()[0]["stage"], "sent")
        self.router.close()
        restored = Router(self.home, url="http://127.0.0.1:0", agent_factory=factory)
        self.router = restored
        restored.start()
        self.assertEqual(len(self.pending_requests()), 1)
        result = restored.receive_external("qq", "recover2", peer="bob", message={"text": "yes"})
        self.assertTrue(result.get("matched"))
        self.wait_until(
            lambda: len([e for e in events_of(self.home, sender["id"]) if e.get("kind") == "turn_start"]) >= 2,
            timeout=8,
            message="restored expect match notice was not delivered",
        )
        self.wait(sender["id"])
        self.assertEqual(self.pending_requests(), [])

    # ---- delayed messages ----------------------------------------------------------------------------------------- #
    def test_message_delay_s_agent_delivery_and_wake(self) -> None:
        chat = self.create_chat("local", "delayedtarget")
        push_script(chat["id"], text_step("handled delayed message"))
        result = self.router.send(
            {
                "source": "channel:local:test-sender",
                "target": f"agent:{chat['id']}",
                "message": {"text": "check back later"},
                "delay_s": 0.2,
                "description": "test message",
            }
        )
        self.assertTrue(result.get("scheduled"))
        self.assertTrue(result.get("accepted"))
        self.assertEqual(result.get("target"), f"agent:{chat['id']}")
        self.assertGreater(result.get("deliver_at"), time.time())
        self.assertEqual(self.router.pending_agent_count(chat["id"]), 0)
        session = cfg.session_dir(self.home, chat["id"])
        self.wait_until(
            lambda: "check back later" in transcript_text(self.home, session),
            message="delayed agent message was not delivered",
        )
        self.wait(chat["id"])
        self.assertIn("handled delayed message", transcript_text(self.home, session))
        state = json.loads(
            (self.home / "runtime" / "scheduled-messages.json").read_text(encoding="utf-8")
        )
        self.assertEqual(state["delayed"], [])
        events = [
            json.loads(line)
            for line in (self.home / "runtime" / "scheduled-events.jsonl")
            .read_text(encoding="utf-8")
            .splitlines()
            if line.strip()
        ]
        self.assertEqual(events[-1]["job"], result["id"])
        self.assertEqual(events[-1]["result"]["delivered"], "agent")

    def test_message_delay_s_channel_send(self) -> None:
        sender = self.create_chat("local", "delaysender")
        result = self.router.send(
            {
                "source": f"agent:{sender['id']}",
                "target": "channel:local:delayedchannel:bob",
                "message": {"text": "delayed"},
                "delay_s": 0.25,
                "description": "delayed channel send",
            }
        )
        self.assertTrue(result.get("scheduled"))
        self.assertEqual(local_channel.replies(self.home), [])
        outbox = self.wait_outbox("local", 1)
        self.assertEqual(len(outbox), 1)
        self.assertEqual(outbox[0]["message"]["text"], "delayed")
        self.assertEqual(outbox[0]["message"], {"text": "delayed"})
        self.wait_until(
            lambda: self.pending_requests() == [],
            message="delayed channel send pending was not cleared",
        )

    def test_message_delay_s_persists_across_restart(self) -> None:
        chat = self.create_chat("local", "delayedrestart")
        push_script(chat["id"], text_step("delayed after restart ok"))
        result = self.router.send(
            {
                "source": "channel:local:test-sender",
                "target": f"agent:{chat['id']}",
                "message": {"text": "after restart"},
                "delay_s": 0.3,
                "description": "test message",
            }
        )
        self.assertTrue(result.get("scheduled"))
        self.router.close()
        state = json.loads(
            (self.home / "runtime" / "scheduled-messages.json").read_text(encoding="utf-8")
        )
        self.assertEqual([job["id"] for job in state["delayed"]], [result["id"]])
        self.assertEqual(state["delayed"][0]["kind"], "agent")
        self.assertEqual(state["delayed"][0]["target_id"], chat["id"])
        self.router = Router(self.home, url="http://127.0.0.1:0", agent_factory=factory)
        self.router.start()
        session = cfg.session_dir(self.home, chat["id"])
        self.wait_until(
            lambda: "after restart" in transcript_text(self.home, session),
            timeout=8,
            message="persisted delayed message was not delivered after restart",
        )
        self.wait(chat["id"])
        state = json.loads(
            (self.home / "runtime" / "scheduled-messages.json").read_text(encoding="utf-8")
        )
        self.assertEqual(state["delayed"], [])

    def test_runtime_clock_tick_handles_scheduled_channel_and_pending_items(self) -> None:
        sender = self.create_chat("local", "clocksender")
        push_script(
            sender["id"],
            text_step("clock tick ack"),
            text_step("clock timeout ack"),
            text_step("clock self ack"),
        )
        self.router.send(
            {
                "source": f"agent:{sender['id']}",
                "target": "channel:local:clocktarget:bob",
                "message": {"text": "tick"},
                "delay_s": 0.05,
                "description": "clock delayed send",
            }
        )
        self.router.send(
            {
                "source": f"agent:{sender['id']}",
                "target": "channel:local:clockexpect:bob",
                "message": {"text": "wait"},
                "timeout_s": 0.05,
                "description": "clock timeout",
            }
        )
        self.router.send(
            {
                "source": f"agent:{sender['id']}",
                "target": f"agent:{sender['id']}",
                "message": {"text": "clock ping"},
                "delay_s": 0.05,
                "description": "clock ping",
            }
        )
        clock_threads = [
            thread for thread in threading.enumerate() if thread.name == "multi-freehand-clock"
        ]
        self.assertEqual(len(clock_threads), 1)
        for separated in (
            "multi-freehand-poller",
            "multi-freehand-channel-scheduler",
            "multi-freehand-scheduled-messages",
        ):
            self.assertFalse(any(thread.name == separated for thread in threading.enumerate()))
        outbox = self.wait_outbox("local", 2)
        self.assertEqual([(r["target"], r["message"]) for r in outbox], [
            ("channel:local:clockexpect:bob", {"text": "wait"}),
            ("channel:local:clocktarget:bob", {"text": "tick"}),
        ])
        self.wait_until(
            lambda: self.pending_requests() == [],
            message="runtime clock did not expire the pending request",
        )
        self.wait_until(
            lambda: len(
                [
                    event
                    for event in events_of(self.home, sender["id"])
                    if event.get("kind") == "turn_start"
                ]
            )
            >= 1,
            message="runtime clock did not wake the delayed self message",
        )
        self.wait(sender["id"])

    # ---- agent send / expect deadlines ---------------------------------------------------------------------------- #
    def test_agent_message_timeout_notice_and_mailbox_cleanup(self) -> None:
        sender = self.create_chat("local", "agenttimeoutsender")
        target = self.create_chat("local", "agenttimeouttarget")
        source = f"agent:{sender['id']}"
        ready = self.home / "timeout-ready"
        release = self.home / "timeout-release"
        command = f"touch {ready}; while [ ! -f {release} ]; do sleep 0.02; done"
        push_script(target["id"], tool_step("bash", {"command": command}), text_step("target done"))
        push_script(sender["id"], text_step("agent timeout noticed"))
        self.router.send(
            {
                "source": source,
                "target": f"agent:{target['id']}",
                "message": {"text": "hold target busy"},
                "delivery": "queue",
                "description": "hold target busy",
            }
        )
        deadline = time.time() + 5
        while not ready.exists() and time.time() < deadline:
            time.sleep(0.02)
        self.assertTrue(ready.exists(), "target bash did not start")
        result = self.router.send(
            {
                "source": source,
                "target": f"agent:{target['id']}",
                "message": {"text": "will expire in mailbox"},
                "delivery": "queue",
                "description": "target busy",
                "timeout_s": 0.15,
            }
        )
        self.assertEqual(result.get("delivered"), "agent")
        self.assertEqual(self.router.pending_agent_count(target["id"]), 1)
        self.wait_until(
            lambda: any(e.get("kind") == "turn_start" for e in events_of(self.home, sender["id"])),
            timeout=8,
            message="agent message timeout notice was not delivered",
        )
        self.wait(sender["id"])
        notice = [
            event["inputs"][0]["message"]
            for event in events_of(self.home, sender["id"])
            if event.get("kind") == "turn_start"
        ][-1]
        self.assertEqual(notice["type"], "message_timeout")
        self.assertEqual(notice["status"], "timeout")
        self.assertEqual(notice["timeout"], 0.15)
        self.assertEqual(notice["description"], "target busy")
        self.assertEqual(notice["target"], f"agent:{target['id']}")
        self.assertIn("timed out", notice["error"])
        self.assertEqual(self.router.pending_agent_count(target["id"]), 0)
        self.assertEqual(self.pending_requests(), [])
        release.write_text("go", encoding="utf-8")
        self.wait(target["id"], timeout=10)
        target_inputs = [
            item
            for event in events_of(self.home, target["id"])
            if event.get("kind") == "turn_start"
            for item in event.get("inputs", [])
        ]
        self.assertNotIn("will expire in mailbox", json.dumps(target_inputs, ensure_ascii=False))
        state = json.loads(
            (self.home / "runtime" / "agent-mailboxes.json").read_text(encoding="utf-8")
        )
        self.assertEqual(set(state), {"version", "mailboxes"})
        self.assertEqual(state["mailboxes"], {})
        self.assertNotIn(
            "will expire in mailbox",
            transcript_text(self.home, cfg.session_dir(self.home, target["id"])),
        )

    def test_agent_expect_timeout_sends_unified_notice_and_keeps_payload(self) -> None:
        sender = self.create_chat("local", "agentexpectsender")
        target = self.create_chat("local", "agentexpecttarget")
        source = f"agent:{sender['id']}"
        target_source = f"agent:{target['id']}"

        def boom(_agent):
            raise RuntimeError("target stopped")

        push_script(target["id"], boom)
        push_script(sender["id"], text_step("agent expect timeout ack"))
        self.router.send(
            {
                "source": source,
                "target": target_source,
                "message": {"text": "question"},
                "expect": {"want": "answer"},
                "delivery": "queue",
                "description": "await agent reply",
                "timeout_s": 0.15,
            }
        )
        self.wait_until(
            lambda: any(e.get("kind") == "turn_start" for e in events_of(self.home, sender["id"])),
            timeout=8,
            message="agent expect timeout notice was not delivered",
        )
        self.wait(sender["id"])
        notices = [
            event["inputs"][0]["message"]
            for event in events_of(self.home, sender["id"])
            if event.get("kind") == "turn_start"
        ]
        self.assertEqual([notice["type"] for notice in notices], ["message_timeout"])
        notice = notices[-1]
        self.assertEqual(notice["status"], "timeout")
        self.assertEqual(notice["timeout"], 0.15)
        self.assertEqual(notice["description"], "await agent reply")
        self.assertEqual(notice["target"], target_source)
        self.assertIn("timed out", notice["error"])
        target_inputs = [
            event["inputs"][0]
            for event in events_of(self.home, target["id"])
            if event.get("kind") == "turn_start"
        ]
        self.assertEqual(target_inputs[-1]["message"], {"text": "question"})
        self.assertEqual(target_inputs[-1]["expect"], {"want": "answer"})
        self.assertEqual(target_inputs[-1]["description"], "await agent reply")
        self.assertEqual(target_inputs[-1]["timeout_s"], 0.15)
        state = json.loads(
            (self.home / "runtime" / "agent-mailboxes.json").read_text(encoding="utf-8")
        )
        self.assertEqual(set(state), {"version", "mailboxes"})
        self.assertEqual(state["mailboxes"], {})
        self.assertEqual(self.pending_requests(), [])

    def test_agent_expect_matches_reply_without_timeout_notice(self) -> None:
        sender = self.create_chat("local", "agentmatchsender")
        target = self.create_chat("local", "agentmatchtarget")
        source = f"agent:{sender['id']}"
        target_source = f"agent:{target['id']}"
        push_script(
            target["id"],
            tool_step(
                "message",
                {
                    "source": target_source,
                    "target": source,
                    "message": {"text": "pong", "want": "pong"},
                    "description": "answer ping",
                },
            ),
            text_step("target done"),
        )
        push_script(sender["id"], text_step("sender got pong"))
        self.router.send(
            {
                "source": source,
                "target": target_source,
                "message": {"text": "ping"},
                "expect": {"want": "pong"},
                "delivery": "queue",
                "description": "await pong",
                "timeout_s": 5,
            }
        )
        self.wait(target["id"], timeout=10)
        self.wait(sender["id"], timeout=10)
        target_inputs = [
            event["inputs"][0]
            for event in events_of(self.home, target["id"])
            if event.get("kind") == "turn_start"
        ]
        self.assertEqual(target_inputs[-1]["message"], {"text": "ping"})
        self.assertEqual(target_inputs[-1]["expect"], {"want": "pong"})
        sender_turns = [
            event
            for event in events_of(self.home, sender["id"])
            if event.get("kind") == "turn_start"
        ]
        self.assertEqual(len(sender_turns), 1)
        self.assertEqual(sender_turns[0]["inputs"][0]["message"], {"text": "pong", "want": "pong"})
        state = json.loads(
            (self.home / "runtime" / "agent-mailboxes.json").read_text(encoding="utf-8")
        )
        self.assertEqual(set(state), {"version", "mailboxes"})
        self.assertEqual(state["mailboxes"], {})
        self.assertEqual(self.pending_requests(), [])
        self.router._tick_runtime(time.time() + 10)
        self.assertEqual(
            [
                event
                for event in events_of(self.home, sender["id"])
                if event.get("kind") == "turn_start"
            ],
            sender_turns,
        )

    def test_agent_expect_requires_reply_fields(self) -> None:
        sender = self.create_chat("local", "agentfieldssender")
        target = self.create_chat("local", "agentfieldstarget")
        source = f"agent:{sender['id']}"
        target_source = f"agent:{target['id']}"
        observed: list[list[dict]] = []

        def pending_requests_at_gate(_agent) -> dict:
            observed.append(self.pending_requests())
            return text_step("premature end without required fields")

        push_script(
            target["id"],
            tool_step(
                "message",
                {
                    "source": target_source,
                    "target": source,
                    "message": {"text": "unrelated reply"},
                    "description": "unrelated reply",
                },
            ),
            pending_requests_at_gate,
            tool_step(
                "message",
                {
                    "source": target_source,
                    "target": source,
                    "message": {"want": "pong", "text": "structured reply"},
                    "description": "structured reply",
                },
            ),
            text_step("done after required fields"),
        )
        for index in range(3):
            push_script(sender["id"], text_step(f"sender reply {index}"))
        self.router.send(
            {
                "source": source,
                "target": target_source,
                "message": {"text": "ping"},
                "expect": {"want": "pong"},
                "delivery": "queue",
                "description": "need structured reply",
                "timeout_s": 10,
            }
        )
        self.wait(target["id"], timeout=10)
        self.wait(sender["id"], timeout=10)
        self.assertEqual(len(observed), 1)
        self.assertEqual(len(observed[0]), 1)
        self.assertEqual(observed[0][0]["kind"], "agent")
        self.assertEqual(observed[0][0]["expect"], {"want": "pong"})
        self.assertEqual(observed[0][0]["description"], "need structured reply")
        self.assertEqual(observed[0][0]["timeout_s"], 10)
        target_events = events_of(self.home, target["id"])
        expect_gates = [event for event in target_events if event.get("kind") == "expect_gate"]
        self.assertEqual(len(expect_gates), 1)
        self.assertEqual(expect_gates[0].get("deliveries"), 1)
        self.assertIn(
            "done after required fields",
            transcript_text(self.home, cfg.session_dir(self.home, target["id"])),
        )
        sender_inputs = [
            item["message"]
            for event in events_of(self.home, sender["id"])
            if event.get("kind") == "turn_start"
            for item in event.get("inputs", [])
        ]
        self.assertEqual(
            sender_inputs,
            [
                {"text": "unrelated reply"},
                {"want": "pong", "text": "structured reply"},
            ],
        )
        state = json.loads(
            (self.home / "runtime" / "agent-mailboxes.json").read_text(encoding="utf-8")
        )
        self.assertEqual(set(state), {"version", "mailboxes"})
        self.assertEqual(state["mailboxes"], {})
        self.assertEqual(self.pending_requests(), [])
        sender_turns = [
            event
            for event in events_of(self.home, sender["id"])
            if event.get("kind") == "turn_start"
        ]
        self.router._tick_runtime(time.time() + 60)
        self.assertEqual(
            [
                event
                for event in events_of(self.home, sender["id"])
                if event.get("kind") == "turn_start"
            ],
            sender_turns,
        )

    def test_agent_timeout_without_expect_accepts_any_reply(self) -> None:
        sender = self.create_chat("local", "agentanyreplysender")
        target = self.create_chat("local", "agentanyreplytarget")
        source = f"agent:{sender['id']}"
        target_source = f"agent:{target['id']}"
        push_script(
            target["id"],
            tool_step(
                "message",
                {
                    "source": target_source,
                    "target": source,
                    "message": {"text": "plain ack"},
                    "description": "plain ack",
                },
            ),
            text_step("target done"),
        )
        push_script(sender["id"], text_step("sender ack"))
        self.router.send(
            {
                "source": source,
                "target": target_source,
                "message": {"text": "ping"},
                "delivery": "queue",
                "description": "any reply",
                "timeout_s": 10,
            }
        )
        self.wait(target["id"], timeout=10)
        self.wait(sender["id"], timeout=10)
        self.assertFalse(
            any(e.get("kind") == "expect_gate" for e in events_of(self.home, target["id"]))
        )
        target_inputs = [
            event["inputs"][0]
            for event in events_of(self.home, target["id"])
            if event.get("kind") == "turn_start"
        ]
        self.assertIsNone(target_inputs[-1]["expect"])
        self.assertEqual(target_inputs[-1]["timeout_s"], 10)
        self.assertEqual(self.pending_requests(), [])
        state = json.loads(
            (self.home / "runtime" / "agent-mailboxes.json").read_text(encoding="utf-8")
        )
        self.assertEqual(set(state), {"version", "mailboxes"})
        self.assertEqual(state["mailboxes"], {})
        sender_inputs = [
            item["message"]
            for event in events_of(self.home, sender["id"])
            if event.get("kind") == "turn_start"
            for item in event.get("inputs", [])
        ]
        self.assertEqual(sender_inputs, [{"text": "plain ack"}])
        sender_turns = [
            event
            for event in events_of(self.home, sender["id"])
            if event.get("kind") == "turn_start"
        ]
        self.router._tick_runtime(time.time() + 60)
        self.assertEqual(
            [
                event
                for event in events_of(self.home, sender["id"])
                if event.get("kind") == "turn_start"
            ],
            sender_turns,
        )

    def test_agent_timeout_persists_across_restart(self) -> None:
        sender = self.create_chat("local", "agentpersistsender")
        target = self.create_chat("local", "agentpersisttarget")
        source = f"agent:{sender['id']}"
        push_script(sender["id"], text_step("persisted agent timeout ack"))

        def boom(_agent):
            raise RuntimeError("target stopped")

        push_script(target["id"], boom)
        result = self.router.send(
            {
                "source": source,
                "target": f"agent:{target['id']}",
                "message": {"text": "persist timeout"},
                "delivery": "queue",
                "description": "survive restart",
                "timeout_s": 5,
            }
        )
        self.assertEqual(result.get("delivered"), "agent")
        self.wait(target["id"], timeout=10)
        path = self.home / "runtime" / "pending-requests.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(len(data["requests"]), 1)
        request = data["requests"][0]
        self.assertEqual(request["kind"], "agent")
        self.assertEqual(request["id"], result["id"])
        self.assertEqual(request["description"], "survive restart")
        self.assertEqual(request["timeout_s"], 5)
        self.router.close()
        self.router = Router(self.home, url="http://127.0.0.1:0", agent_factory=factory)
        self.assertEqual(len(self.pending_requests()), 1)
        self.router._tick_runtime(time.time() + 10)
        self.wait_until(
            lambda: any(e.get("kind") == "turn_start" for e in events_of(self.home, sender["id"])),
            timeout=8,
            message="persisted agent timeout notice was not delivered",
        )
        self.wait(sender["id"])
        notice = [
            event["inputs"][0]["message"]
            for event in events_of(self.home, sender["id"])
            if event.get("kind") == "turn_start"
        ][-1]
        self.assertEqual(notice["type"], "message_timeout")
        self.assertEqual(notice["description"], "survive restart")
        self.assertEqual(notice["timeout"], 5)
        self.assertEqual(self.pending_requests(), [])
        self.assertEqual(self.router.pending_agent_count(target["id"]), 0)

    def test_agent_timeout_covers_steer_queue_and_delayed_queue(self) -> None:
        sender = self.create_chat("local", "alltimeoutsender")
        target = self.create_chat("local", "alltimeouttarget")
        source = f"agent:{sender['id']}"
        ready = self.home / "alltimeout-ready"
        release = self.home / "alltimeout-release"
        command = f"touch {ready}; while [ ! -f {release} ]; do sleep 0.02; done"
        push_script(target["id"], tool_step("bash", {"command": command}), text_step("target done"))
        for _ in range(3):
            push_script(sender["id"], text_step("noticed timeout"))
        self.router.send(
            {
                "source": source,
                "target": f"agent:{target['id']}",
                "message": {"text": "busy"},
                "delivery": "queue",
                "description": "hold target busy",
            }
        )
        deadline = time.time() + 5
        while not ready.exists() and time.time() < deadline:
            time.sleep(0.02)
        self.assertTrue(ready.exists(), "target bash did not start")
        self.router.send(
            {
                "source": source,
                "target": f"agent:{target['id']}",
                "message": {"text": "steer expires"},
                "delivery": "steer",
                "description": "steer expiry",
                "timeout_s": 0.15,
            }
        )
        self.router.send(
            {
                "source": source,
                "target": f"agent:{target['id']}",
                "message": {"text": "queue expires"},
                "delivery": "queue",
                "description": "queue expiry",
                "timeout_s": 0.15,
            }
        )
        self.router.send(
            {
                "source": source,
                "target": f"agent:{target['id']}",
                "message": {"text": "delayed expires"},
                "delivery": "queue",
                "delay_s": 0.05,
                "description": "delayed expiry",
                "timeout_s": 0.15,
            }
        )

        def timeout_notices() -> list[dict]:
            return [
                item["message"]
                for event in events_of(self.home, sender["id"])
                if event.get("kind") == "turn_start"
                for item in event.get("inputs", [])
                if (item.get("message") or {}).get("type") == "message_timeout"
            ]

        self.wait_until(
            lambda: len(timeout_notices()) >= 3,
            timeout=8,
            message="all timeout notices were not delivered",
        )
        release.write_text("go", encoding="utf-8")
        self.wait(target["id"], timeout=10)
        self.wait(sender["id"])
        notices = timeout_notices()
        self.assertEqual(
            sorted(notice["description"] for notice in notices),
            ["delayed expiry", "queue expiry", "steer expiry"],
        )
        self.assertTrue(all(notice["type"] == "message_timeout" for notice in notices))
        transcript = transcript_text(self.home, cfg.session_dir(self.home, target["id"]))
        self.assertNotIn("steer expires", transcript)
        self.assertNotIn("queue expires", transcript)
        self.assertNotIn("delayed expires", transcript)
        state = json.loads(
            (self.home / "runtime" / "agent-mailboxes.json").read_text(encoding="utf-8")
        )
        self.assertEqual(set(state), {"version", "mailboxes"})
        self.assertEqual(state["mailboxes"], {})
        self.assertEqual(self.pending_requests(), [])

    # ---- inbound raw payload -------------------------------------------------------------------------------------- #
    def test_raw_inbound_and_local_viewer_preserve_payload(self) -> None:
        chat = self.create_chat("local", "rawacct")
        raw = {"text": "  keep  ", "nested": {"a": 1}, "list": [1, 2]}
        push_script(chat["id"], text_step("ok"))
        self.router.receive_external("local", "rawacct", peer="bob", message=raw)
        self.wait(chat["id"])
        inputs = [
            event["inputs"][0]["message"]
            for event in events_of(self.home, chat["id"])
            if event.get("kind") == "turn_start"
        ]
        self.assertEqual(inputs[-1], raw)

        other = self.create_chat("local", "rawmod")
        push_script(other["id"], text_step("ok"))
        self.router.receive_external("local", "rawmod", peer="bob", message="  string raw  ")
        self.wait(other["id"])
        other_inputs = [
            event["inputs"][0]["message"]
            for event in events_of(self.home, other["id"])
            if event.get("kind") == "turn_start"
        ]
        self.assertEqual(other_inputs[-1], {"raw": "  string raw  "})

        push_script("chat-local-viewerraw", text_step("ok"))
        submitted = viewer.submit_chat(self.home, self.router, "viewerraw", "  spaced  ")
        self.wait("chat-local-viewerraw")
        viewer_inputs = [
            event["inputs"][0]["message"]
            for event in events_of(self.home, "chat-local-viewerraw")
            if event.get("kind") == "turn_start"
        ]
        self.assertEqual(
            viewer_inputs[-1],
            {"text": "  spaced  ", "conversation_id": submitted["conversationId"]},
        )

    def test_channel_receive_delivery_modes(self) -> None:
        queued = self.create_chat("local", "queuemode")
        push_script(queued["id"], text_step("handled"))
        self.router.receive_external(
            "local", "queuemode", peer="bob", message={"text": "queue direct"}, delivery="queue"
        )
        self.wait(queued["id"])
        queue_turns = [
            e for e in events_of(self.home, queued["id"]) if e.get("kind") == "turn_start"
        ]
        self.assertEqual(len(queue_turns), 1)
        self.assertEqual(queue_turns[0]["inputs"][0]["delivery"], "queue")
        self.assertIn(
            "queue direct", transcript_text(self.home, cfg.session_dir(self.home, queued["id"]))
        )

        steered = self.create_chat("local", "steermode")
        push_script(steered["id"], text_step("steered"))
        self.router.receive_external(
            "local", "steermode", peer="bob", message={"text": "steer direct"}, delivery="steer"
        )
        self.wait(steered["id"])
        steer_turns = [
            e for e in events_of(self.home, steered["id"]) if e.get("kind") == "turn_start"
        ]
        self.assertEqual(len(steer_turns), 1)
        self.assertEqual(steer_turns[0]["inputs"][0]["delivery"], "steer")
        self.assertIn(
            "steer direct", transcript_text(self.home, cfg.session_dir(self.home, steered["id"]))
        )
        for invalid in ("later", "inject", "followup"):
            with self.assertRaisesRegex(ValueError, "delivery"):
                self.router.receive_external(
                    "local", "queuemode", peer="bob", message={"text": "bad"}, delivery=invalid
                )

    # ---- deliver: steer while running ------------------------------------------------------------------------------ #
    def test_running_turn_steer(self) -> None:
        alice = self.create_chat("local", "alice")
        ready = self.home / "ready"
        release = self.home / "release"
        command = f"touch {ready}; while [ ! -f {release} ]; do sleep 0.02; done"
        observed: list[str] = []

        def finish(agent: ScriptedAgent) -> dict:
            observed.append(json.dumps(agent.items, ensure_ascii=False))
            return text_step("finished")

        push_script(
            alice["id"],
            tool_step("bash", {"command": command}),
            finish,
            text_step("queued finished"),
        )
        self.router.send(
            {
                "source": "channel:local:test-sender",
                "target": f"agent:{alice['id']}",
                "message": {"text": "start turn"},
                "delivery": "queue",
                "description": "test message",
            }
        )
        deadline = time.time() + 5
        while not ready.exists() and time.time() < deadline:
            time.sleep(0.02)
        self.assertTrue(ready.exists(), "bash tool did not start")
        self.router.send(
            {
                "source": "channel:local:test-sender",
                "target": f"agent:{alice['id']}",
                "message": {"text": "steer note"},
                "delivery": "steer",
                "description": "test message",
            }
        )
        self.router.send(
            {
                "source": "channel:local:test-sender",
                "target": f"agent:{alice['id']}",
                "message": {"text": "queue note"},
                "delivery": "queue",
                "description": "test message",
            }
        )
        release.write_text("go", encoding="utf-8")
        self.wait(alice["id"], timeout=10)
        self.assertEqual(len(observed), 1)
        self.assertIn("steer note", observed[0])
        self.assertNotIn("queue note", observed[0])
        turn_starts = [e for e in events_of(self.home, alice["id"]) if e.get("kind") == "turn_start"]
        self.assertEqual(len(turn_starts), 2)
        self.assertEqual(turn_starts[0]["inputs"][0]["message"]["text"], "start turn")
        self.assertEqual(turn_starts[1]["inputs"][0]["message"]["text"], "queue note")
        self.assertEqual(turn_starts[1]["inputs"][0]["delivery"], "queue")
        transcript = transcript_text(self.home, cfg.session_dir(self.home, alice["id"]))
        self.assertIn("steer note", transcript)
        self.assertIn("queue note", transcript)
        self.assertIn("finished", transcript)
        self.assertIn("queued finished", transcript)

    def test_take_agent_pending_takes_all_and_filters_steer(self) -> None:
        alice = self.create_chat("local", "pendingtake")
        for delivery, text in (("queue", "queued"), ("steer", "steered")):
            self.router._mailboxes.enqueue(
                alice["id"],
                {
                    "source": "channel:local:test-sender",
                    "target": f"agent:{alice['id']}",
                    "delivery": delivery,
                    "message": {"text": text},
                },
            )
        steered = self.router.take_agent_pending(alice["id"], ("steer",))
        self.assertEqual([item["message"]["text"] for item in steered], ["steered"])
        self.assertEqual(self.router.pending_agent_count(alice["id"]), 1)
        pending = self.router.take_agent_pending(alice["id"])
        self.assertEqual([item["message"]["text"] for item in pending], ["queued"])
        self.assertEqual(self.router.pending_agent_count(alice["id"]), 0)

    def test_agent_deliveries_are_owned_by_router_mailbox(self) -> None:
        alice = self.create_chat("local", "alice")
        self.router._mailboxes.enqueue(
            alice["id"],
            {
                "source": "channel:local:test-sender",
                "target": f"agent:{alice['id']}",
                "message": {"text": "pending in router"},
                "delivery": "queue",
            },
        )
        self.assertEqual(self.router.pending_agent_count(alice["id"]), 1)
        mailbox_path = self.home / "runtime" / "agent-mailboxes.json"
        self.assertTrue(mailbox_path.exists())
        data = json.loads(mailbox_path.read_text(encoding="utf-8"))
        self.assertEqual(
            data["mailboxes"][alice["id"]][0]["message"], {"text": "pending in router"}
        )
        self.assertEqual(list(self.home.rglob("inbox.json")), [])
        self.router.close()
        restored = Router(self.home, url="http://127.0.0.1:0", agent_factory=factory)
        self.addCleanup(restored.close)
        self.assertEqual(restored.pending_agent_count(alice["id"]), 1)

    # ---- MCP through the CLI --------------------------------------------------------------------------------------- #
    def test_mcp_cli_and_prompt_note(self) -> None:
        server = self.home / "fake_mcp.py"
        server.write_text(
            "import json, sys\n"
            "for line in sys.stdin:\n"
            "    msg = json.loads(line)\n"
            "    method = msg.get('method')\n"
            "    if method == 'initialize':\n"
            "        out = {'protocolVersion': '2025-06-18', 'capabilities': {'tools': {}}, "
            "'serverInfo': {'name': 'fake', 'version': '1'}}\n"
            "    elif method == 'tools/list':\n"
            "        out = {'tools': [{'name': 'echo', 'description': 'Echo text', "
            "'inputSchema': {'type': 'object', 'properties': {'text': {'type': 'string'}}}}]}\n"
            "    elif method == 'tools/call':\n"
            "        args = msg.get('params', {}).get('arguments', {}) or {}\n"
            "        out = {'content': [{'type': 'text', 'text': 'echo:' + str(args.get('text', ''))}]}\n"
            "    else:\n"
            "        continue\n"
            "    print(json.dumps({'jsonrpc': '2.0', 'id': msg.get('id'), 'result': out}), flush=True)\n",
            encoding="utf-8",
        )
        cfg.write_config(
            self.home,
            {
                "mcp_servers": {
                    "fake": {"command": sys.executable, "args": [str(server)]},
                }
            },
        )
        prompt = prompts.system_prompt(self.home)
        self.assertIn("## MCP servers", prompt)
        self.assertIn("- fake", prompt)
        self.assertIn("multi-freehand mcp tools <server>", prompt)
        env = {
            **os.environ,
            "MULTI_FREEHAND_HOME": str(self.home),
            "PYTHONPATH": str(REPO_ROOT),
        }
        tools = subprocess.run(
            [sys.executable, "-m", "multi_freehand", "mcp", "tools", "fake"],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("echo", tools.stdout)
        self.assertIn("Echo text", tools.stdout)
        called = subprocess.run(
            [
                sys.executable,
                "-m",
                "multi_freehand",
                "mcp",
                "call",
                "fake",
                "echo",
                '{"text": "hi"}',
            ],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(called.stdout.strip(), "echo:hi")

    # ---- ABox model adapter plugin -------------------------------------------------------------------------------- #
    def test_abox_adapter_and_provider_adaptation(self) -> None:
        ids = {p["id"] for p in plugin_registry.list_plugins(self.home)}
        self.assertIn("abox", ids)
        abox = next(p for p in plugin_registry.list_plugins(self.home) if p["id"] == "abox")
        self.assertTrue(abox.get("modelAdapter"))
        self.assertFalse(abox["enabled"])
        plugin_registry.set_plugin_enabled(self.home, "abox", True)
        request = {
            "body": {"model": "m", "prompt_cache_key": "old"},
            "headers": {"Authorization": "Bearer t"},
            "session": "session-1",
        }
        expected = hashlib.sha256(b"session-1").hexdigest()
        adapted = plugins.adapt_model_request(self.home, "abox", request)
        self.assertEqual(adapted["body"]["model"], "m")
        self.assertEqual(adapted["body"]["prompt_cache_key"], expected)
        self.assertEqual(adapted["headers"]["Authorization"], "Bearer t")
        self.assertEqual(adapted["headers"]["session_id"], expected)
        self.assertEqual(adapted["headers"]["x-client-request-id"], expected)
        self.assertEqual(adapted["headers"]["x-session-affinity"], expected)
        self.assertEqual(json.loads(adapted["headers"]["extra"]), {"session_id": expected})

        seed_request = {
            "body": {"model": "seed-2.0-lite", "messages": [{"role": "user", "content": "hi"}]},
            "headers": {},
            "session": "session-seed",
        }
        seed_adapted = plugins.adapt_model_request(self.home, "abox", seed_request)
        self.assertNotIn("caching", seed_adapted["body"])
        self.assertNotIn("store", seed_adapted["body"])
        self.assertEqual(
            seed_adapted["body"]["prompt_cache_key"],
            hashlib.sha256(b"session-seed").hexdigest(),
        )

        seen: list[dict] = []

        class DummyAgent:
            meta = {"session_id": "session-2"}

            @staticmethod
            def model_adapter(payload: dict) -> dict:
                seen.append(payload)
                return {"body": {**payload["body"], "adapted": True}, "headers": {"x-test": "1"}}

        body, headers = providers.adapt_model_request(
            DummyAgent(), {"model": "m"}, {"Content-Type": "application/json"}
        )
        self.assertEqual(body, {"model": "m", "adapted": True})
        self.assertEqual(headers, {"x-test": "1"})
        self.assertEqual(seen[0]["session"], "session-2")

        self.router.create_chat("local", "alice")
        cfg.write_config(self.home, {"model_adapter": "abox"})
        worker = self.router.worker_for("chat-local-alice")
        self.assertEqual(worker._model_adapter_name(), "abox")

        plugin = plugin_registry.get_plugin(self.home, "abox")
        assert plugin is not None
        manifest_path = Path(plugin["path"]) / "plugin.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["enabled"] = False
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        with self.assertRaisesRegex(plugin_registry.PluginError, "disabled"):
            plugins.adapt_model_request(self.home, "abox", request)

    # ---- web viewer ----------------------------------------------------------------------------------------------- #
    def test_web_viewer_instance_controls(self) -> None:
        class FakeInstance:
            def __init__(self) -> None:
                self.state = "running"

            def status(self) -> str:
                return self.state

            def start(self) -> str:
                self.state = "running"
                return self.state

            def stop(self) -> str:
                self.state = "stopped"
                return self.state

        instance = FakeInstance()
        server = start_viewer(self.home, 0, host="127.0.0.1", router=self.router, instance=instance)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with urllib.request.urlopen(base + "/", timeout=10) as response:
            html = response.read().decode("utf-8")
        self.assertIn('id="instanceToggle"', html)
        self.assertIn("api/instance", html)
        self.assertIn("toggleInstance", html)
        self.assertEqual(
            request_viewer_json(base, "/api/workbench")["instance"],
            {"available": True, "state": "running"},
        )
        self.assertEqual(
            request_viewer_json(base, "/api/instance/stop", "POST", {}),
            {"available": True, "state": "stopped"},
        )
        self.assertEqual(
            request_viewer_json(base, "/api/workbench")["instance"],
            {"available": True, "state": "stopped"},
        )
        self.assertEqual(
            request_viewer_json(base, "/api/instance/start", "POST", {}),
            {"available": True, "state": "running"},
        )

    def test_web_viewer_workbench_trace_and_plugins(self) -> None:
        env_key = "MULTI_FREEHAND_VIEWER_TEST_KEY"
        self.addCleanup(os.environ.pop, env_key, None)
        cfg.write_config(
            self.home,
            {
                "api_key_env": env_key,
                "context_window": 100000,
                "visualization": {"port": 0},
            },
        )
        chat = self.create_chat("local", "default", title="Local viewer")
        server = start_viewer(self.home, 0, host="127.0.0.1", router=self.router)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_address[1]}"

        request_json = partial(request_viewer_json, base)

        with urllib.request.urlopen(base + "/", timeout=10) as response:
            html = response.read().decode("utf-8")
        self.assertIn("Multi-FreeHand", html)
        self.assertNotIn("Xiaoyu", html)
        self.assertIn('src="md.js"', html)
        with urllib.request.urlopen(base + "/md.js", timeout=10) as response:
            md_js = response.read().decode("utf-8")
        self.assertIn("function markdown", md_js)
        self.assertEqual(request_json("/healthz"), {"ok": True, "home": str(self.home), "pid": os.getpid()})

        push_script(chat["id"], text_step("hello reply"))
        sent = request_json("/api/chat", "POST", {"text": "hello user"})
        self.assertEqual(sent["chat"], chat["id"])
        self.wait(chat["id"])
        workbench = request_json("/api/workbench")
        self.assertEqual(workbench["chat"]["line"], chat["id"])
        self.assertEqual([m["text"] for m in workbench["chat"]["messages"]], ["hello user"])
        self.assertEqual(workbench["chat"]["messages"][0]["status"], "done")
        self.assertEqual(workbench["modelCredential"]["keyEnv"], env_key)
        self.assertFalse(workbench["modelCredential"]["configured"])
        plugin_entry = next(p for p in workbench["plugins"] if p["id"] == "lark")
        self.assertTrue(plugin_entry["enabled"])
        self.assertNotIn("restartRequired", plugin_entry)
        self.assertIn("configSchema", plugin_entry)
        self.assertNotIn("local", [p["id"] for p in workbench["plugins"]])

        credential = request_json("/api/model/credential", "PUT", {"value": " secret-token "})
        self.assertEqual(credential, {"keyEnv": env_key, "configured": True})
        self.assertEqual(os.environ.get(env_key), "secret-token")
        credentials_file = self.home / "runtime" / "credentials.json"
        self.assertEqual(credentials_file.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(credentials_file.read_text(encoding="utf-8")), {env_key: "secret-token"})

        configured = request_json("/api/plugins/lark/config", "PUT", {"config": {"accounts": {"x": {"listen": True}}}})
        self.assertEqual(configured["config"], {"accounts": {"x": {"listen": True}}})
        disabled = request_json("/api/plugins/lark/enabled", "PUT", {"enabled": False})
        self.assertEqual(disabled, {"id": "lark", "enabled": False})
        updated = request_json("/api/plugins/lark/enabled", "PUT", {"enabled": True})
        self.assertTrue(updated["enabled"])

        # Auto-create a local Chat when the workbench posts to a fresh account.
        fresh = "chat-local-fresh"
        push_script(fresh, text_step("fresh reply"))
        request_json("/api/chat", "POST", {"account": "fresh", "text": "fresh input"})
        self.wait(fresh)
        fresh_workbench = request_json("/api/workbench?account=fresh")
        self.assertEqual([m["text"] for m in fresh_workbench["chat"]["messages"]], ["fresh input"])

        # Write a trace for the chat session and exercise snapshot/steps/step-context.
        session_root = cfg.session_dir(self.home, chat["id"])
        session_root.mkdir(parents=True, exist_ok=True)
        trace = calltrace.Trace(calltrace.trace_dir(session_root))
        body1 = {
            "model": "test-model",
            "input": [
                {"type": "message", "role": "developer",
                 "content": [{"type": "input_text", "text": "You are a test"}]},
                {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hello user"}]}
            ],
            "tools": [{"name": "bash", "description": "run bash", "parameters": {"type": "object"}}],
        }
        n1 = trace.request(body1, "input", 1)
        trace.response(
            n1,
            True,
            ts=time.time(),
            status="completed",
            output=[
                {"type": "reasoning", "summary": [{"type": "summary_text", "text": "thinking"}]},
                {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "calling"}]},
                {"type": "function_call", "call_id": "c1", "name": "bash", "arguments": '{"command":"echo hi"}'},
            ],
            usage={
                "input_tokens": 100,
                "input_tokens_details": {"cached_tokens": 20, "cache_write_tokens": 5},
                "output_tokens": 10,
            },
        )
        body2 = {
            "model": "test-model",
            "input": [
                *body1["input"],
                {"type": "function_call", "call_id": "c1", "name": "bash", "arguments": '{"command":"echo hi"}'},
                {"type": "function_call_output", "call_id": "c1", "output": "hi\n"},
            ],
            "tools": body1["tools"],
        }
        n2 = trace.request(body2, "input", 2)
        trace.response(
            n2,
            True,
            ts=time.time(),
            status="completed",
            output=[
                {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "done"}]}
            ],
            usage={"input_tokens": 120, "output_tokens": 5},
        )
        viewer._VIEW_CACHE["at"] = 0.0
        snapshot = request_json("/api/snapshot")
        state = snapshot["snapshot"]["state"]
        self.assertIn(chat["id"], state["lines"])
        self.assertEqual(state["lines"][chat["id"]]["binding"],
                         {"type": "channel", "channel": "local", "account": chat["account"]})
        turns = [t for t in state["turns"].values() if t["lineId"] == chat["id"]]
        self.assertEqual(len(turns), 1)
        self.assertEqual(turns[0]["status"], "completed")
        message_texts = [m["parts"][0]["text"] for m in state["messages"].values() if m["toLineId"] == chat["id"]]
        self.assertIn("hello user", message_texts)
        self.assertNotIn("hello reply", message_texts)
        inbound_message = next(
            m for m in state["messages"].values() if m["parts"][0]["text"] == "hello user"
        )
        self.assertEqual(
            inbound_message["params"],
            {
                "source": "channel:local:default:viewer",
                "target": f"agent:{chat['id']}",
                "description": "inbound message from channel:local:default:viewer",
                "message": {"text": "hello user", "conversation_id": sent["conversationId"]},
                "delivery": "remind",
            },
        )

        steps_payload = request_json("/api/steps")
        steps = steps_payload["lines"][chat["id"]]
        self.assertEqual(len(steps), 2)
        first = steps[0]
        self.assertEqual(first["model"], "test-model")
        self.assertNotIn("text", first)
        self.assertNotIn("reasoning", first)
        self.assertEqual(first["usage"]["inputTokens"], 75)
        self.assertEqual(first["usage"]["cacheReadTokens"], 20)
        self.assertEqual(first["usage"]["cacheWriteTokens"], 5)
        self.assertEqual(first["tools"][0]["name"], "bash")
        self.assertTrue(first["tools"][0]["ok"])
        self.assertNotIn("arguments", first["tools"][0])
        self.assertNotIn("result", first["tools"][0])
        windowed_steps = request_json("/api/steps?minutes=5")["lines"][chat["id"]]
        self.assertEqual(len(windowed_steps), 2)
        self.assertEqual(windowed_steps[0]["id"], first["id"])
        self.assertEqual(windowed_steps[0]["tools"][0]["start"], first["tools"][0]["start"])
        compressed_request = urllib.request.Request(
            base + "/api/steps", headers={"accept-encoding": "gzip"}
        )
        with urllib.request.urlopen(compressed_request, timeout=10) as response:
            self.assertEqual(response.headers.get("content-encoding"), "gzip")
            compressed = json.loads(gzip.decompress(response.read()).decode("utf-8"))
        self.assertEqual(compressed["lines"][chat["id"]][0]["model"], "test-model")
        step_id = first["id"]
        context_payload = request_json(
            "/api/step-context?lineId="
            + urllib.parse.quote(chat["id"])
            + "&stepId="
            + urllib.parse.quote(step_id, safe="")
        )
        context = context_payload["context"]
        self.assertEqual(context["window"], 100000)
        self.assertEqual(context["inputTokens"], 75)
        self.assertEqual(context["cacheReadTokens"], 20)
        self.assertEqual(context["cacheWriteTokens"], 5)
        self.assertEqual(context["outputTokens"], 10)
        self.assertEqual(
            context["inputTokens"] + context["cacheReadTokens"] + context["cacheWriteTokens"] + context["outputTokens"],
            110,
        )
        self.assertEqual([s["key"] for s in context["segments"]][:2], ["system", "tools"])
        self.assertEqual([s["role"] for s in context["turnSegments"]], ["user"])
        self.assertEqual(context["turnSegments"][0]["content"][0]["text"], "hello user")
        self.assertEqual(
            [s["outputKind"] for s in context["outputSegments"]], ["reasoning", "text", "call"]
        )
        self.assertEqual(context["calls"][0]["model"], "test-model")

        # Message-tool delivery ids anchor received messages to their sending turn.
        anchored_messages = {
            "mid-1": {
                "messageId": "mid-1",
                "fromLineId": "chat-local-viewer",
                "toLineId": "task-1",
                "turnId": "chat-local-viewer:t2",
            }
        }
        anchored_steps = {
            "chat-local-viewer": [
                {
                    "id": "chat-local-viewer:t2:call-1",
                    "tools": [
                        {
                            "name": "message",
                            "arguments": json.dumps({"target": "agent:task-1"}),
                            "result": json.dumps(
                                {"ok": True, "delivered": "agent", "agent": "task-1", "id": "mid-1"}
                            ),
                            "start": 10,
                            "end": 20,
                        }
                    ],
                }
            ]
        }
        viewertrace._attach_send_anchors(anchored_messages, anchored_steps)
        self.assertEqual(anchored_messages["mid-1"]["sourceTurnId"], "chat-local-viewer:t2")
        self.assertEqual(anchored_messages["mid-1"]["sentAt"], 20)

        # Outbound channel message-tool calls appear as messages on the sender line.
        channel_messages: dict[str, dict] = {}
        channel_steps = {
            "chat-local-viewer": [
                {
                    "id": "chat-local-viewer:t2:call-3",
                    "lineId": "chat-local-viewer",
                    "start": 30,
                    "tools": [
                        {
                            "name": "message",
                            "arguments": json.dumps(
                                {
                                    "source": "agent:chat-local-viewer",
                                    "target": "channel:local:viewer:viewer",
                                    "description": "echo hi",
                                    "timeout_s": 5,
                                    "message": {"text": "echo hi", "timeout_s": 99, "description": "raw"},
                                    "delivery": "queue",
                                }
                            ),
                            "result": json.dumps(
                                {
                                    "ok": True,
                                    "queued": True,
                                    "accepted": True,
                                    "delivered": "channel",
                                    "target": "channel:local:viewer:viewer",
                                    "id": "channel-job-1",
                                }
                            ),
                            "start": 30,
                            "end": 40,
                        }
                    ],
                }
            ]
        }
        viewertrace._attach_channel_sends(channel_messages, channel_steps)
        self.assertIn("channel-job-1", channel_messages)
        outbound = channel_messages["channel-job-1"]
        self.assertEqual(outbound["fromLineId"], "chat-local-viewer")
        self.assertEqual(outbound["toLineId"], "channel:local:viewer:viewer")
        self.assertEqual(outbound["role"], "assistant")
        self.assertEqual(outbound["sourceTurnId"], "chat-local-viewer:t2")
        self.assertEqual(outbound["sentAt"], 40)
        self.assertEqual(outbound["parts"][0]["text"], "echo hi")
        self.assertEqual(outbound["params"]["description"], "echo hi")
        self.assertEqual(outbound["params"]["timeout_s"], 5)
        self.assertEqual(
            outbound["params"]["message"],
            {"text": "echo hi", "timeout_s": 99, "description": "raw"},
        )

    def test_viewer_step_turn_context_segments(self) -> None:
        chat = self.create_chat("local", "turn-context")
        session_root = cfg.session_dir(self.home, chat["id"])
        session_root.mkdir(parents=True, exist_ok=True)
        trace = calltrace.Trace(calltrace.trace_dir(session_root))
        body1 = {
            "model": "test-model",
            "input": [
                {"type": "message", "role": "developer",
                 "content": [{"type": "input_text", "text": "You are a test"}]},
                {"type": "message", "role": "developer",
                 "content": [{"type": "input_text", "text": "[harness] turn prefix\n## Role"}]},
                {"type": "message", "role": "user",
                 "content": [{"type": "input_text", "text": "hello turn"}]},
            ],
        }
        n1 = trace.request(body1, "input", 1, step=1, inputs=[body1["input"][2]])
        trace.response(
            n1,
            True,
            ts=time.time(),
            status="completed",
            output=[{"type": "function_call", "call_id": "c1", "name": "bash", "arguments": "{}"}],
            usage={"input_tokens": 10, "output_tokens": 5},
        )
        trace.tool_result(1, "c1", "ok")
        body2 = {
            "model": "test-model",
            "input": [
                *body1["input"],
                {"type": "function_call", "call_id": "c1", "name": "bash", "arguments": "{}"},
                {"type": "function_call_output", "call_id": "c1", "output": "ok"},
            ],
        }
        n2 = trace.request(body2, "input", 1, step=2)
        trace.response(
            n2,
            True,
            ts=time.time(),
            status="completed",
            output=[{"type": "message", "role": "assistant",
                     "content": [{"type": "output_text", "text": "done"}]}],
            usage={"input_tokens": 20, "output_tokens": 5},
        )
        first = viewertrace.step_context(self.home, chat["id"], f"{chat['id']}:t1:call-{n1}")["context"]
        first_turn = first["turnSegments"]
        self.assertEqual([s["key"] for s in first_turn], ["turn:0", "turn:1"])
        self.assertEqual([s["role"] for s in first_turn], ["developer", "user"])
        self.assertIn("[harness] turn prefix", first_turn[0]["content"][0]["text"])
        self.assertEqual(first_turn[1]["content"][0]["text"], "hello turn")
        first_step = first["stepSegments"]
        self.assertEqual([s["key"] for s in first_step], ["step:0", "output:0", "result:0"])
        self.assertEqual([s["role"] for s in first_step], ["user", "assistant", "tool"])
        self.assertEqual(first_step[0]["content"][0]["text"], "hello turn")
        self.assertEqual(first_step[1]["outputKind"], "call")
        self.assertEqual(first_step[1]["content"][0]["type"], "tool-call")
        self.assertEqual(first_step[1]["content"][0]["name"], "bash")
        self.assertEqual(first_step[2]["content"][0]["text"], "ok")

        second = viewertrace.step_context(self.home, chat["id"], f"{chat['id']}:t1:call-{n2}")["context"]
        second_turn = second["turnSegments"]
        self.assertEqual([s["key"] for s in second_turn], ["turn:0", "turn:1", "turn:2", "turn:3"])
        self.assertEqual([s["role"] for s in second_turn], ["developer", "user", "assistant", "tool"])
        self.assertEqual(second_turn[2]["kind"], "call")
        self.assertEqual(second_turn[2]["content"][0]["type"], "tool-call")
        self.assertEqual(second_turn[3]["content"][0]["text"], "ok")
        self.assertNotIn("system", [s["key"] for s in second_turn])
        second_step = second["stepSegments"]
        self.assertEqual([s["key"] for s in second_step], ["output:0"])
        self.assertEqual([s["role"] for s in second_step], ["assistant"])
        self.assertEqual(second_step[0]["outputKind"], "text")
        self.assertEqual(second_step[0]["content"][0]["text"], "done")

        body3 = {
            "model": "test-model",
            "input": [
                *body2["input"],
                {"type": "message", "role": "assistant",
                 "content": [{"type": "output_text", "text": "done"}]},
                {"type": "message", "role": "developer",
                 "content": [{"type": "input_text", "text": "[harness] turn prefix\n## Role"}]},
                {"type": "message", "role": "user",
                 "content": [{"type": "input_text", "text": "next turn"}]},
            ],
        }
        n3 = trace.request(body3, "input", 2, step=3, inputs=[body3["input"][-1]])
        trace.response(
            n3,
            True,
            ts=time.time(),
            status="completed",
            output=[{"type": "message", "role": "assistant",
                     "content": [{"type": "output_text", "text": "next reply"}]}],
            usage={"input_tokens": 30, "output_tokens": 5},
        )
        third = viewertrace.step_context(self.home, chat["id"], f"{chat['id']}:t2:call-{n3}")["context"]
        self.assertEqual([s["role"] for s in third["turnSegments"]], ["developer", "user"])
        third_step = third["stepSegments"]
        self.assertEqual([s["key"] for s in third_step], ["step:0", "output:0"])
        self.assertEqual([s["role"] for s in third_step], ["user", "assistant"])
        self.assertEqual(third_step[0]["content"][0]["text"], "next turn")
        self.assertEqual(third_step[1]["outputKind"], "text")
        self.assertEqual(third_step[1]["content"][0]["text"], "next reply")

    def test_viewer_step_context_orders_runtime_hint_call_result(self) -> None:
        chat = self.create_chat("local", "step-order")
        session_root = cfg.session_dir(self.home, chat["id"])
        session_root.mkdir(parents=True, exist_ok=True)
        trace = calltrace.Trace(calltrace.trace_dir(session_root))
        body1 = {
            "model": "test-model",
            "input": [
                {"type": "message", "role": "developer",
                 "content": [{"type": "input_text", "text": "You are a test"}]},
                {"type": "message", "role": "developer",
                 "content": [{"type": "input_text", "text": "[harness] turn prefix\n## Role"}]},
                {"type": "message", "role": "user",
                 "content": [{"type": "input_text", "text": "hello"}]},
            ],
        }
        n1 = trace.request(body1, "input", 1, step=1, inputs=[body1["input"][2]])
        trace.response(
            n1,
            True,
            ts=time.time(),
            status="completed",
            output=[{"type": "function_call", "call_id": "c1", "name": "bash", "arguments": "{}"}],
            usage={"input_tokens": 10, "output_tokens": 5},
        )
        trace.tool_result(1, "c1", "ok")
        body2 = {
            "model": "test-model",
            "input": [
                *body1["input"],
                {"type": "function_call", "call_id": "c1", "name": "bash", "arguments": "{}"},
                {"type": "function_call_output", "call_id": "c1", "output": "ok"},
                {"type": "message", "role": "developer",
                 "content": [{"type": "input_text", "text": "[harness] runtime hint"}]},
            ],
        }
        n2 = trace.request(body2, "input", 1, step=2, hints=[body2["input"][-1]])
        trace.response(
            n2,
            True,
            ts=time.time(),
            status="completed",
            output=[{"type": "function_call", "call_id": "c2", "name": "bash", "arguments": "{}"}],
            usage={"input_tokens": 20, "output_tokens": 5},
        )
        trace.tool_result(2, "c2", "second ok")
        body3 = {
            "model": "test-model",
            "input": [
                *body2["input"],
                {"type": "function_call", "call_id": "c2", "name": "bash", "arguments": "{}"},
                {"type": "function_call_output", "call_id": "c2", "output": "second ok"},
            ],
        }
        n3 = trace.request(body3, "input", 1, step=3)
        trace.response(
            n3,
            True,
            ts=time.time(),
            status="completed",
            output=[{"type": "message", "role": "assistant",
                     "content": [{"type": "output_text", "text": "done"}]}],
            usage={"input_tokens": 30, "output_tokens": 5},
        )
        first = viewertrace.step_context(self.home, chat["id"], f"{chat['id']}:t1:call-{n1}")["context"]["stepSegments"]
        self.assertEqual([s["key"] for s in first], ["step:0", "output:0", "result:0"])
        self.assertEqual([s["role"] for s in first], ["user", "assistant", "tool"])
        self.assertEqual(first[0]["content"][0]["text"], "hello")
        self.assertEqual(first[1]["outputKind"], "call")
        self.assertEqual(first[1]["content"][0]["id"], "c1")
        self.assertEqual(first[2]["content"][0]["text"], "ok")
        self.assertEqual(first[2]["source"], "c1")
        second = viewertrace.step_context(self.home, chat["id"], f"{chat['id']}:t1:call-{n2}")["context"]["stepSegments"]
        self.assertEqual([s["key"] for s in second], ["step:0", "output:0", "result:0"])
        self.assertEqual([s["role"] for s in second], ["developer", "assistant", "tool"])
        self.assertEqual([s["label"] for s in second], ["#1 · developer", "工具调用", "工具结果"])
        self.assertEqual(second[0]["content"][0]["text"], "[harness] runtime hint")
        self.assertEqual(second[1]["outputKind"], "call")
        self.assertEqual(second[1]["content"][0]["id"], "c2")
        self.assertEqual(second[2]["content"][0]["text"], "second ok")
        self.assertEqual(second[2]["source"], "c2")

    def test_viewer_groups_retries_by_step_and_uses_success_output(self) -> None:
        chat = self.create_chat("local", "step-retry")
        session_root = cfg.session_dir(self.home, chat["id"])
        session_root.mkdir(parents=True, exist_ok=True)
        trace = calltrace.Trace(calltrace.trace_dir(session_root))
        body = {
            "model": "test-model",
            "input": [
                {"type": "message", "role": "user",
                 "content": [{"type": "input_text", "text": "hello"}]},
            ],
        }
        inputs = [body["input"][0]]
        n1 = trace.request(body, "input", 1, step=1, inputs=inputs)
        trace.response(n1, False, status=429, error="busy", usage={"input_tokens": 5})
        n2 = trace.request(body, "input", 1, step=1, inputs=inputs)
        trace.response(
            n2,
            True,
            status="completed",
            output=[{"type": "message", "role": "assistant",
                     "content": [{"type": "output_text", "text": "ok"}]}],
            usage={"input_tokens": 10, "output_tokens": 2},
        )
        view = viewertrace.build_view(self.home)
        steps = view["steps"]["lines"][chat["id"]]
        self.assertEqual(len(steps), 1)
        self.assertTrue(steps[0]["id"].endswith(f":call-{n1}"))
        self.assertEqual(steps[0]["status"], "completed")
        context = viewertrace.step_context(self.home, chat["id"], steps[0]["id"])["context"]
        self.assertEqual([s["role"] for s in context["stepSegments"]], ["user", "assistant"])
        self.assertEqual(context["stepSegments"][0]["content"][0]["text"], "hello")
        self.assertEqual(context["stepSegments"][1]["content"][0]["text"], "ok")
        self.assertEqual(context["inputTokens"], 10)
        self.assertEqual(context["outputTokens"], 2)

    def test_viewer_context_segments_split_assistant_blocks(self) -> None:
        chat = self.create_chat("local", "assistant-blocks")
        session_root = cfg.session_dir(self.home, chat["id"])
        session_root.mkdir(parents=True, exist_ok=True)
        trace = calltrace.Trace(calltrace.trace_dir(session_root))
        body = {
            "model": "test-model",
            "messages": [
                {"role": "developer", "content": "[harness] turn prefix\n## Role"},
                {"role": "user", "content": "hello"},
                {
                    "role": "assistant",
                    "content": "visible",
                    "reasoning_content": "hidden",
                    "tool_calls": [
                        {"id": "c1", "type": "function", "function": {"name": "bash", "arguments": "{}"}}
                    ],
                },
                {"role": "tool", "tool_call_id": "c1", "content": "ok"},
            ],
        }
        n1 = trace.request(body, "messages", 1)
        trace.response(
            n1,
            True,
            ts=time.time(),
            status="completed",
            output=[
                {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "done"}]},
                {"type": "function_call", "call_id": "c2", "name": "bash", "arguments": "{}"},
            ],
            usage={"input_tokens": 30, "output_tokens": 5},
        )
        context = viewertrace.step_context(self.home, chat["id"], f"{chat['id']}:t1:call-{n1}")["context"]
        assistant_segments = [s for s in context["segments"] if s["key"].startswith("message:2")]
        self.assertEqual([s["kind"] for s in assistant_segments], ["reasoning", "text", "call"])
        self.assertEqual(
            [block["type"] for segment in assistant_segments for block in segment["content"]],
            ["reasoning", "text", "tool-call"],
        )
        self.assertEqual(
            [s["key"] for s in assistant_segments],
            ["message:2:0", "message:2:1", "message:2:2"],
        )
        turn_segments = context["turnSegments"]
        self.assertEqual(
            [s["role"] for s in turn_segments],
            ["developer", "user", "assistant", "assistant", "assistant", "tool"],
        )
        self.assertEqual(
            [s.get("kind") for s in turn_segments],
            [None, None, "reasoning", "text", "call", None],
        )
        self.assertEqual(
            [s["key"] for s in turn_segments],
            ["turn:0", "turn:1", "turn:2", "turn:3", "turn:4", "turn:5"],
        )
        self.assertEqual([s["outputKind"] for s in context["outputSegments"]], ["text", "call"])
        step_calls = [s for s in context["stepSegments"] if s.get("outputKind") == "call"]
        self.assertEqual(len(step_calls), 1)
        self.assertEqual(step_calls[0]["key"], "output:1")
        self.assertEqual(step_calls[0]["content"][0]["type"], "tool-call")

    def test_web_viewer_trace_window_payloads(self) -> None:
        now_ms = int(time.time() * 1000)
        old_ms = now_ms - 3600 * 1000
        recent_ms = now_ms - 1000
        view = {
            "generatedAt": now_ms,
            "snapshot": {
                "state": {
                    "lines": {},
                    "cards": {},
                    "artifacts": {},
                    "turns": {
                        "a:t1": {"turnId": "a:t1", "lineId": "a", "startedAt": old_ms, "completedAt": old_ms + 1000},
                        "a:t2": {"turnId": "a:t2", "lineId": "a", "startedAt": recent_ms, "completedAt": recent_ms + 200},
                    },
                    "messages": {
                        "old": {"messageId": "old", "createdAt": old_ms, "parts": [{"type": "text", "text": "old"}]},
                        "new": {"messageId": "new", "createdAt": recent_ms, "parts": [{"type": "text", "text": "new"}]},
                        "sent": {
                            "messageId": "sent",
                            "createdAt": old_ms,
                            "sentAt": recent_ms,
                            "parts": [{"type": "text", "text": "sent"}],
                        },
                    },
                },
                "summaries": {},
                "thoughts": {},
            },
            "steps": {
                "lines": {
                    "a": [
                        {
                            "id": "a:t1:call-1",
                            "lineId": "a",
                            "turn": 1,
                            "step": 1,
                            "start": old_ms,
                            "end": old_ms + 1000,
                            "status": "completed",
                            "model": "m",
                            "text": "old",
                            "reasoning": "old",
                            "tools": [{"name": "bash", "start": old_ms, "end": old_ms + 500, "ok": True}],
                        },
                        {
                            "id": "a:t1:call-2",
                            "lineId": "a",
                            "turn": 1,
                            "step": 2,
                            "start": recent_ms,
                            "end": recent_ms + 200,
                            "status": "completed",
                            "model": "m",
                            "text": "new",
                            "reasoning": "new",
                            "tools": [
                                {
                                    "name": "bash",
                                    "start": recent_ms,
                                    "end": recent_ms + 100,
                                    "ok": True,
                                    "arguments": '{"command":"ls"}',
                                    "result": "huge output",
                                },
                                {
                                    "name": "channel.send",
                                    "start": recent_ms,
                                    "end": recent_ms + 200,
                                    "ok": True,
                                    "arguments": '{"target":"channel:x"}',
                                    "result": '{"ok":true}',
                                },
                            ],
                        },
                    ]
                },
                "errors": {},
            },
        }
        full_snapshot = viewer.trace_snapshot_payload(view, None)
        historical = viewer.trace_window({"start": [str(old_ms)], "end": [str(old_ms + 1000)]}, now_ms)
        historical_state = viewer.trace_snapshot_payload(view, historical)["state"]
        self.assertEqual(set(historical_state["turns"]), {"a:t1"})
        self.assertEqual(set(historical_state["messages"]), {"old", "sent"})
        self.assertEqual([s["id"] for s in viewer.trace_steps_payload(view, historical)["lines"]["a"]],
                         ["a:t1:call-1"])
        self.assertIn("old", full_snapshot["state"]["messages"])
        latest = viewer.trace_window({"minutes": ["5"]}, now_ms)
        windowed = viewer.trace_snapshot_payload(view, latest)
        self.assertNotIn("old", windowed["state"]["messages"])
        self.assertIn("new", windowed["state"]["messages"])
        self.assertIn("sent", windowed["state"]["messages"])
        self.assertNotIn("a:t1", windowed["state"]["turns"])
        self.assertIn("a:t2", windowed["state"]["turns"])
        all_steps = viewer.trace_steps_payload(view, None)
        self.assertEqual([step["id"] for step in all_steps["lines"]["a"]], ["a:t1:call-1", "a:t1:call-2"])
        self.assertNotIn("text", all_steps["lines"]["a"][0])
        windowed_steps = viewer.trace_steps_payload(view, latest)
        kept = windowed_steps["lines"]["a"]
        self.assertEqual([step["id"] for step in kept], ["a:t1:call-2"])
        self.assertNotIn("text", kept[0])
        self.assertNotIn("reasoning", kept[0])
        self.assertEqual(kept[0]["tools"][0], {"name": "bash", "start": recent_ms, "end": recent_ms + 100, "ok": True})
        self.assertEqual(kept[0]["tools"][1]["arguments"], '{"target":"channel:x"}')
        self.assertEqual(kept[0]["tools"][1]["result"], '{"ok":true}')
        self.assertEqual(
            latest,
            (now_ms - 5 * 60_000 - viewer.TRACE_WINDOW_MARGIN_MS, now_ms),
        )
        self.assertIsNone(viewer.trace_window({}, now_ms))
        for query in ({"minutes": ["0"]}, {"minutes": ["abc"]}, {"start": ["1"]},
                      {"start": ["20"], "end": ["10"]}):
            with self.assertRaises(ValueError):
                viewer.trace_window(query, now_ms)

    def test_web_viewer_trace_window_keeps_steps_of_kept_turn(self) -> None:
        now_ms = int(time.time() * 1000)
        old_ms = now_ms - 3600 * 1000
        recent_ms = now_ms - 1000
        view = {
            "generatedAt": now_ms,
            "snapshot": {
                "state": {
                    "lines": {},
                    "cards": {},
                    "artifacts": {},
                    "turns": {
                        "chat:t1": {
                            "turnId": "chat:t1",
                            "lineId": "chat",
                            "startedAt": old_ms,
                            "completedAt": recent_ms,
                        }
                    },
                    "messages": {},
                },
                "summaries": {},
                "thoughts": {},
            },
            "steps": {
                "lines": {
                    "chat": [
                        {
                            "id": "chat:t1:call-1",
                            "lineId": "chat",
                            "turn": 1,
                            "step": 1,
                            "start": old_ms,
                            "end": old_ms + 1000,
                            "status": "completed",
                            "model": "m",
                            "text": "old",
                            "reasoning": "",
                            "tools": [],
                        },
                        {
                            "id": "chat:t1:call-2",
                            "lineId": "chat",
                            "turn": 1,
                            "step": 2,
                            "start": recent_ms,
                            "end": recent_ms + 100,
                            "status": "completed",
                            "model": "m",
                            "text": "new",
                            "reasoning": "",
                            "tools": [],
                        },
                    ]
                },
                "errors": {},
            },
        }
        windowed = viewer.trace_steps_payload(view, viewer.trace_window({"minutes": ["5"]}, now_ms))
        self.assertEqual(
            [step["id"] for step in windowed["lines"]["chat"]],
            ["chat:t1:call-1", "chat:t1:call-2"],
        )

    def test_web_viewer_conversations_reuse_local_chat(self) -> None:
        chat = self.create_chat("local", "default", title="Local viewer")
        server = start_viewer(self.home, 0, host="127.0.0.1", router=self.router)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_address[1]}"

        request_json = partial(request_viewer_json, base)

        first = request_json("/api/conversations", "POST", {"title": "Topic A"})["conversation"]
        second = request_json("/api/conversations", "POST", {})["conversation"]
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual(second["title"], "New conversation")

        push_script(chat["id"], text_step("reply a"))
        sent_a = request_json(
            "/api/chat",
            "POST",
            {"text": "question a", "conversationId": first["id"]},
        )
        self.assertEqual(sent_a["chat"], chat["id"])
        self.assertEqual(sent_a["conversationId"], first["id"])
        self.wait(chat["id"])

        push_script(chat["id"], text_step("reply b"))
        sent_b = request_json(
            "/api/chat",
            "POST",
            {"text": "question b", "conversationId": second["id"]},
        )
        self.assertEqual(sent_b["chat"], chat["id"])
        self.wait(chat["id"])

        self.assertEqual(
            [path.name for path in (self.home / "agents").iterdir() if path.name.startswith("chat-local-default")],
            ["chat-local-default"],
        )
        first_view = request_json("/api/workbench?conversation=" + first["id"])
        self.assertEqual(first_view["chat"]["conversationId"], first["id"])
        self.assertEqual([m["text"] for m in first_view["chat"]["messages"]], ["question a"])
        self.assertEqual(len(first_view["conversations"]), 2)
        self.assertEqual(
            {item["id"]: item["title"] for item in first_view["conversations"]},
            {first["id"]: "Topic A", second["id"]: "question b"},
        )
        second_view = request_json("/api/workbench?conversation=" + second["id"])
        self.assertEqual([m["text"] for m in second_view["chat"]["messages"]], ["question b"])
        pet = request_json("/api/pet/messages?conversation=" + first["id"])
        self.assertEqual(pet["line"], chat["id"])
        self.assertEqual([m["text"] for m in pet["messages"]], ["question a"])

        before_new = len(request_json("/api/workbench")["conversations"])
        push_script(chat["id"], text_step("reply c"))
        sent_c = request_json("/api/chat", "POST", {"text": "question c", "newConversation": True})
        self.wait(chat["id"])
        self.assertEqual(sent_c["chat"], chat["id"])
        third_view = request_json("/api/workbench?conversation=" + sent_c["conversationId"])
        self.assertEqual(len(third_view["conversations"]), before_new + 1)
        self.assertEqual(
            next(item["title"] for item in third_view["conversations"] if item["id"] == sent_c["conversationId"]),
            "question c",
        )
        self.assertEqual([m["text"] for m in third_view["chat"]["messages"]], ["question c"])

    def test_web_viewer_conversation_delete(self) -> None:
        chat = self.create_chat("local", "default", title="Local viewer")
        server = start_viewer(self.home, 0, host="127.0.0.1", router=self.router)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_address[1]}"

        request_json = partial(request_viewer_json, base)

        first = request_json("/api/conversations", "POST", {"title": "Topic A"})["conversation"]
        second = request_json("/api/conversations", "POST", {})["conversation"]
        push_script(chat["id"], text_step("reply a"))
        request_json("/api/chat", "POST", {"text": "question a", "conversationId": first["id"]})
        self.wait(chat["id"])
        push_script(chat["id"], text_step("reply b"))
        request_json("/api/chat", "POST", {"text": "question b", "conversationId": second["id"]})
        self.wait(chat["id"])

        renamed = request_json("/api/conversations/" + first["id"], "PUT", {"title": "Topic A renamed"})
        self.assertEqual(renamed, {"id": first["id"], "title": "Topic A renamed"})
        workbench = request_json("/api/workbench?conversation=" + first["id"])
        self.assertEqual(workbench["chat"]["title"], "Topic A renamed")
        self.assertEqual(
            next(item["title"] for item in workbench["conversations"] if item["id"] == first["id"]),
            "Topic A renamed",
        )

        deleted = request_json("/api/conversations/" + first["id"], "DELETE")
        self.assertEqual(deleted, {"id": first["id"], "deleted": True})
        stored = json.loads(viewer._conversations_path(self.home).read_text(encoding="utf-8"))
        self.assertIn(first["id"], stored["deleted"]["default"])
        workbench = request_json("/api/workbench")
        self.assertEqual([item["id"] for item in workbench["conversations"]], [second["id"]])
        self.assertEqual(workbench["chat"]["conversationId"], second["id"])
        self.assertEqual([m["text"] for m in workbench["chat"]["messages"]], ["question b"])
        fallback = request_json("/api/workbench?conversation=" + first["id"])
        self.assertEqual(fallback["chat"]["conversationId"], second["id"])
        self.assertEqual([m["text"] for m in fallback["chat"]["messages"]], ["question b"])
        request_json("/api/conversations/" + second["id"], "DELETE")
        empty_view = request_json("/api/workbench")
        self.assertEqual(empty_view["conversations"], [])
        self.assertIsNone(empty_view["chat"]["conversationId"])
        self.assertEqual(empty_view["chat"]["messages"], [])
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            request_json("/api/chat", "POST", {"text": "question again", "conversationId": first["id"]})
        self.assertEqual(ctx.exception.code, 400)

    def test_workbench_chat_shows_outbound_local_messages(self) -> None:
        chat = self.create_chat("local", "bob")
        now_ms = int(time.time() * 1000)
        events = [
            {
                "ts": (now_ms - 10_000) / 1000,
                "agent": f"agent:{chat['id']}",
                "kind": "turn_start",
                "turn": 1,
                "inputs": [
                    {
                        "source": "channel:local:bob:viewer",
                        "delivery": "queue",
                        "message": {"text": "hello"},
                    }
                ],
            },
            {
                "ts": (now_ms - 1_000) / 1000,
                "agent": f"agent:{chat['id']}",
                "kind": "turn_end",
                "turn": 1,
                "status": "replied",
                "summary": "summary that should not replace the outbound message",
            },
        ]
        cfg.append_jsonl(cfg.events_path(self.home, chat["id"]), events[0])
        cfg.append_jsonl(cfg.events_path(self.home, chat["id"]), events[1])
        self.record_local_reply(
            {
                "source": f"agent:{chat['id']}",
                "target": "channel:local:bob:bob",
                "channel": "local",
                "account": "bob",
                "peer": "bob",
                "message": {"text": "hello from agent"},
                "text": "hello from agent",
                "sent": True,
                "at": now_ms - 5_000,
            },
        )
        messages = viewer.workbench_messages(self.home, chat["id"])
        self.assertEqual([m["text"] for m in messages], ["hello", "hello from agent"])
        self.assertEqual([m["role"] for m in messages], ["user", "assistant"])
        self.assertTrue(messages[1]["id"].startswith("outbox:local:bob:"))

    def test_viewer_uses_each_delivery_timestamp_in_batched_turn(self) -> None:
        chat = self.create_chat("local", "bob")
        now_ms = int(time.time() * 1000)
        events = [
            {
                "ts": (now_ms - 10_000) / 1000,
                "agent": f"agent:{chat['id']}",
                "kind": "turn_start",
                "turn": 1,
                "inputs": [
                    {
                        "id": "m1",
                        "source": "channel:local:bob:viewer",
                        "delivery": "queue",
                        "created_at": (now_ms - 9_000) / 1000,
                        "message": {"text": "first"},
                    },
                    {
                        "id": "m2",
                        "source": "channel:local:bob:viewer",
                        "delivery": "queue",
                        "created_at": (now_ms - 8_000) / 1000,
                        "message": {"text": "second"},
                    },
                ],
            },
            {
                "ts": (now_ms - 7_000) / 1000,
                "agent": f"agent:{chat['id']}",
                "kind": "turn_end",
                "turn": 1,
                "status": "replied",
                "summary": "",
            },
        ]
        for entry in events:
            cfg.append_jsonl(cfg.events_path(self.home, chat["id"]), entry)
        view = viewertrace.build_view(self.home)
        messages = view["snapshot"]["state"]["messages"]
        self.assertEqual(messages["m1"]["createdAt"], now_ms - 9_000)
        self.assertEqual(messages["m2"]["createdAt"], now_ms - 8_000)
        workbench = viewer.workbench_messages(self.home, chat["id"])
        self.assertEqual([m["text"] for m in workbench], ["first", "second"])
        self.assertEqual(
            [m["at"] for m in workbench],
            [viewer._iso(now_ms - 9_000), viewer._iso(now_ms - 8_000)],
        )

    def test_viewer_does_not_attach_older_messages_to_reused_task_line(self) -> None:
        chat = self.create_chat("local", "reuse")
        task = self.create_task(actor=f"agent:{chat['id']}")
        record = cfg.read_agent_record(self.home, task["id"])
        record["created_at"] = 2000.0
        cfg.write_agent_record(self.home, record)
        cfg.append_jsonl(
            cfg.events_path(self.home, chat["id"]),
            {
                "ts": 1990.0,
                "agent": f"agent:{chat['id']}",
                "kind": "turn_start",
                "turn": 1,
                "inputs": [
                    {
                        "id": "old",
                        "source": f"agent:{task['id']}",
                        "created_at": 1900.0,
                        "delivery": "queue",
                        "message": {"text": "old result"},
                    },
                    {
                        "id": "new",
                        "source": f"agent:{task['id']}",
                        "created_at": 2100.0,
                        "delivery": "queue",
                        "message": {"text": "new result"},
                    },
                ],
            },
        )
        view = viewertrace.build_view(self.home)
        messages = view["snapshot"]["state"]["messages"]
        self.assertEqual(messages["old"]["fromLineId"], chat["id"])
        self.assertEqual(messages["new"]["fromLineId"], task["id"])

    def test_viewer_closes_orphan_turns_and_failed_steps(self) -> None:
        chat = self.create_chat("local", "orphan")
        session_root = cfg.session_dir(self.home, chat["id"])
        trace = calltrace.Trace(calltrace.trace_dir(session_root))
        body = {
            "model": "test-model",
            "input": [
                {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hi"}]}
            ],
        }
        n1 = trace.request(body, "input", 1)
        time.sleep(0.05)
        n2 = trace.request(body, "input", 1)
        trace.response(
            n2,
            True,
            status="completed",
            output=[
                {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "ok"}]}
            ],
            usage={"input_tokens": 1, "output_tokens": 1},
        )
        reader = calltrace.Reader(calltrace.trace_dir(session_root))
        t1 = viewertrace._ms(reader.requests[n1]["ts"])
        t2 = viewertrace._ms(reader.requests[n2]["ts"])
        first_start = (t1 - 2000) / 1000
        second_start = (t1 - 200) / 1000
        for event in (
            {
                "ts": first_start,
                "agent": f"agent:{chat['id']}",
                "kind": "turn_start",
                "turn": 1,
                "inputs": [],
            },
            {
                "ts": second_start,
                "agent": f"agent:{chat['id']}",
                "kind": "turn_start",
                "turn": 1,
                "inputs": [],
            },
        ):
            cfg.append_jsonl(cfg.events_path(self.home, chat["id"]), event)

        view = viewertrace.build_view(self.home)
        turns = [
            turn
            for turn in view["snapshot"]["state"]["turns"].values()
            if turn["lineId"] == chat["id"]
        ]
        self.assertEqual(len(turns), 2)
        self.assertEqual(turns[0]["status"], "failed")
        self.assertEqual(turns[0]["completedAt"], viewertrace._ms(second_start))
        self.assertEqual(turns[1]["status"], "failed")
        self.assertGreaterEqual(turns[1]["completedAt"], t2)

        steps = view["steps"]["lines"][chat["id"]]
        self.assertEqual([step["status"] for step in steps], ["failed", "completed"])
        self.assertEqual(steps[0]["end"], t2)
        context = viewertrace.step_context(self.home, chat["id"], steps[0]["id"])
        self.assertEqual(context["context"]["calls"][0]["status"], "failed")

    def test_viewer_ignores_stale_running_marker(self) -> None:
        chat = self.create_chat("local", "stale-running")
        session_root = cfg.session_dir(self.home, chat["id"])
        trace = calltrace.Trace(calltrace.trace_dir(session_root))
        body = {
            "model": "test-model",
            "input": [
                {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hi"}]}
            ],
        }
        trace.request(body, "input", 1)
        now = time.time()
        cfg.append_jsonl(
            cfg.events_path(self.home, chat["id"]),
            {
                "ts": now - 1,
                "agent": f"agent:{chat['id']}",
                "kind": "turn_start",
                "turn": 1,
                "inputs": [],
            },
        )
        marker = cfg.running_path(self.home, chat["id"])
        marker.write_text(json.dumps({"turn": 1, "pid": 999999999}), encoding="utf-8")

        view = viewertrace.build_view(self.home)
        self.assertEqual(view["snapshot"]["state"]["lines"][chat["id"]]["runtimeStatus"], "idle")
        turns = [
            turn
            for turn in view["snapshot"]["state"]["turns"].values()
            if turn["lineId"] == chat["id"]
        ]
        self.assertEqual(turns[0]["status"], "failed")
        steps = view["steps"]["lines"][chat["id"]]
        self.assertEqual(steps[0]["status"], "failed")
        context = viewertrace.step_context(self.home, chat["id"], steps[0]["id"])
        self.assertEqual(context["context"]["calls"][0]["status"], "failed")

        marker.write_text(json.dumps({"turn": 1, "pid": os.getpid()}), encoding="utf-8")
        view = viewertrace.build_view(self.home)
        self.assertEqual(view["snapshot"]["state"]["lines"][chat["id"]]["runtimeStatus"], "running")
        self.assertEqual(view["steps"]["lines"][chat["id"]][0]["status"], "running")

    def test_workbench_chat_orders_outbox_and_hides_agent_messages(self) -> None:
        chat = self.create_chat("local", "bob")
        now_ms = int(time.time() * 1000)
        entries = [
            {
                "ts": (now_ms - 10_000) / 1000,
                "agent": f"agent:{chat['id']}",
                "kind": "turn_start",
                "turn": 1,
                "inputs": [
                    {
                        "source": "channel:local:bob:viewer",
                        "delivery": "queue",
                        "message": {"text": "hello"},
                    }
                ],
            },
            {
                "ts": (now_ms - 9_000) / 1000,
                "agent": f"agent:{chat['id']}",
                "kind": "turn_end",
                "turn": 1,
                "status": "replied",
                "summary": "turn summary",
            },
            {
                "ts": (now_ms - 8_000) / 1000,
                "agent": f"agent:{chat['id']}",
                "kind": "turn_start",
                "turn": 2,
                "inputs": [
                    {
                        "source": "channel:local:test-sender",
                        "delivery": "queue",
                        "message": {"status": "internal", "result": "agent to agent"},
                    }
                ],
            },
            {
                "ts": (now_ms - 7_500) / 1000,
                "agent": f"agent:{chat['id']}",
                "kind": "turn_end",
                "turn": 2,
                "status": "replied",
                "summary": "internal summary that should stay hidden",
            },
            {
                "ts": (now_ms - 7_000) / 1000,
                "agent": f"agent:{chat['id']}",
                "kind": "turn_start",
                "turn": 3,
                "inputs": [
                    {
                        "source": "channel:local:test-sender",
                        "delivery": "queue",
                        "message": {"result": "another agent message"},
                    }
                ],
            },
            {
                "ts": (now_ms - 6_000) / 1000,
                "agent": f"agent:{chat['id']}",
                "kind": "turn_end",
                "turn": 3,
                "status": "replied",
                "summary": "",
            },
        ]
        for entry in entries:
            cfg.append_jsonl(cfg.events_path(self.home, chat["id"]), entry)
        for record in (
            {
                "source": f"agent:{chat['id']}",
                "target": "channel:local:bob:bob",
                "channel": "local",
                "account": "bob",
                "peer": "bob",
                "message": {"text": "channel reply"},
                "text": "channel reply",
                "sent": True,
                "at": now_ms - 9_500,
            },
            {
                "source": f"agent:{chat['id']}",
                "target": "channel:local:bob:bob",
                "channel": "local",
                "account": "bob",
                "peer": "bob",
                "message": {"text": "reply after agent message"},
                "text": "reply after agent message",
                "sent": True,
                "at": now_ms - 6_500,
            },
        ):
            self.record_local_reply(record)
        messages = viewer.workbench_messages(self.home, chat["id"])
        self.assertEqual(
            [m["text"] for m in messages],
            ["hello", "channel reply", "reply after agent message"],
        )
        self.assertEqual([m["role"] for m in messages], ["user", "assistant", "assistant"])
        self.assertEqual(messages[0]["at"], viewer._iso(now_ms - 10_000))

    def test_web_viewer_active_agent_settings_and_wake_toggle(self) -> None:
        cfg.write_config(
            self.home,
            {
                "model": "global-model",
                "reasoning_effort": "medium",
                "model_routing": {
                    "version": 1,
                    "roles": {"chat": "role-model", "task": "task-model"},
                    "agents": {},
                },
            },
        )
        chat = self.create_chat("local", "default", title="Local viewer")
        server = start_viewer(self.home, 0, host="127.0.0.1", router=self.router)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_address[1]}"

        request_json = partial(request_viewer_json, base)

        workbench = request_json("/api/workbench")
        active = workbench["activeAgent"]
        self.assertEqual(active["id"], chat["id"])
        self.assertEqual(active["model"], "role-model")
        self.assertEqual(active["modelSource"], "role")
        self.assertEqual(active["modelOverride"], "")
        self.assertEqual(active["reasoningEffort"], "medium")
        self.assertEqual(active["reasoningEffortOverride"], "")
        self.assertTrue(active["wakeEnabled"])

        updated = request_json(
            f"/api/agents/{chat['id']}/settings",
            "PUT",
            {"model": "gpt-6.1-sol", "reasoningEffort": "high", "wakeEnabled": False},
        )["agent"]
        self.assertEqual(updated["model"], "gpt-6.1-sol")
        self.assertEqual(updated["modelOverride"], "gpt-6.1-sol")
        self.assertEqual(updated["modelSource"], "agent")
        self.assertEqual(updated["reasoningEffort"], "high")
        self.assertEqual(updated["reasoningEffortOverride"], "high")
        self.assertFalse(updated["wakeEnabled"])
        config = cfg.read_config(self.home)
        self.assertEqual(config["model_routing"]["agents"][chat["id"]], "gpt-6.1-sol")
        self.assertEqual(
            config["agent_settings"][chat["id"]],
            {"reasoning_effort": "high"},
        )
        record = cfg.read_agent_record(self.home, chat["id"])
        self.assertFalse(record["wake_enabled"])

        session = cfg.session_dir(self.home, chat["id"])
        cfg.ensure_session_config(self.home, session, chat["id"])
        saved = json.loads((session / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["model"], "gpt-6.1-sol")
        self.assertEqual(saved["reasoning_effort"], "high")

        cleared = request_json(
            f"/api/agents/{chat['id']}/settings",
            "PUT",
            {"model": "", "reasoningEffort": ""},
        )["agent"]
        self.assertEqual(cleared["model"], "role-model")
        self.assertEqual(cleared["modelSource"], "role")
        self.assertEqual(cleared["modelOverride"], "")
        self.assertEqual(cleared["reasoningEffort"], "medium")
        self.assertEqual(cleared["reasoningEffortOverride"], "")
        config = cfg.read_config(self.home)
        self.assertNotIn("agent_settings", config)
        self.assertNotIn(chat["id"], config["model_routing"]["agents"])

    def test_web_viewer_agent_wake_prompt_settings(self) -> None:
        chat = self.create_chat("local", "default", title="Wake prompt chat")
        agent_id = chat["id"]
        self.assertEqual(viewer.agent_settings_payload(self.home, cfg.read_agent_record(self.home, agent_id))[
            "wakePrompt"], "")

        updated = viewer.update_agent_settings(self.home, agent_id, {"wakePrompt": "  只汇报飞书未读消息  "})
        self.assertEqual(updated["wakePrompt"], "只汇报飞书未读消息")
        record = cfg.read_agent_record(self.home, agent_id)
        self.assertEqual(record["wake_prompt"], "只汇报飞书未读消息")

        with self.assertRaisesRegex(ValueError, "Unsupported agent settings"):
            viewer.update_agent_settings(self.home, agent_id, {"wake_prompt": "   "})
        updated = viewer.update_agent_settings(self.home, agent_id, {"wakePrompt": "   "})
        self.assertEqual(updated["wakePrompt"], "")
        self.assertNotIn("wake_prompt", cfg.read_agent_record(self.home, agent_id))

        with self.assertRaisesRegex(ValueError, "wakePrompt must be a string"):
            viewer.update_agent_settings(self.home, agent_id, {"wakePrompt": 123})

    def test_web_viewer_delete_agent(self) -> None:
        cfg.write_config(
            self.home,
            {
                "model": "global-model",
                "model_routing": {
                    "version": 1,
                    "roles": {"chat": "role-model", "task": "task-model"},
                    "agents": {},
                },
            },
        )
        chat = self.create_chat("local", "default", title="Local viewer")
        other = self.create_chat("local", "other", title="Other chat")
        task = self.create_task(title="Open task")
        viewer.update_agent_settings(
            self.home,
            other["id"],
            {"model": "gpt-6.1-sol", "reasoningEffort": "high", "wakeEnabled": False},
        )
        viewer.update_runtime_settings(self.home, {"wake": {"target": f"agent:{other['id']}"}})
        cfg.write_text(cfg.agent_file(self.home, other["id"]), "remember this\n")
        self.record_local_reply(
            {
                "source": f"agent:{other['id']}",
                "target": "channel:local:other:viewer",
                "account": "other",
                "message": {"text": "old reply"},
                "at": int(time.time() * 1000),
            },
        )
        self.record_local_reply(
            {
                "source": f"agent:{chat['id']}",
                "target": "channel:local:default:viewer",
                "account": "default",
                "message": {"text": "keep reply"},
                "at": int(time.time() * 1000),
            },
        )
        now_s = time.time()
        self.router._add_pending(
            {
                "id": "pending-other-target",
                "kind": "agent",
                "source": f"agent:{chat['id']}",
                "target": f"agent:{other['id']}",
                "target_id": other["id"],
                "description": "waiting for other",
                "created_at": now_s,
                "deadline_at": now_s + 60,
            }
        )
        self.router._add_pending(
            {
                "id": "pending-other-source",
                "kind": "agent",
                "source": f"agent:{other['id']}",
                "target": f"agent:{chat['id']}",
                "target_id": chat["id"],
                "description": "other waiting",
                "created_at": now_s,
                "deadline_at": now_s + 60,
            }
        )
        self.router._mailboxes.schedule_delayed(
            {
                "id": "delay-other",
                "kind": "agent",
                "target": f"agent:{other['id']}",
                "target_id": other["id"],
                "source": f"agent:{chat['id']}",
                "deliver_at": now_s + 3600,
            }
        )
        server = start_viewer(self.home, 0, host="127.0.0.1", router=self.router)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_address[1]}"

        request_json = partial(request_viewer_json, base)

        deleted_chat = request_json(f"/api/agents/{other['id']}", "DELETE")
        self.assertEqual(deleted_chat["deleted"], other["id"])
        self.assertEqual([item["id"] for item in deleted_chat["chatAgents"]], [chat["id"]])
        self.assertEqual(deleted_chat["runtime"]["wake"]["target"], "")
        self.assertIsNone(cfg.read_agent_record(self.home, other["id"]))
        self.assertFalse(cfg.agent_dir(self.home, other["id"]).exists())
        self.assertFalse(cfg.skill_dir(self.home, other["id"]).exists())
        self.assertFalse((self.home / "skills" / "ownerless").exists())
        self.assertEqual(self.pending_requests(), [])
        self.assertEqual([item["message"]["text"] for item in local_channel.replies(self.home)], ["keep reply"])
        scheduled = json.loads(
            (self.home / "runtime" / "scheduled-messages.json").read_text(encoding="utf-8")
        )
        self.assertEqual(scheduled["delayed"], [])
        config = cfg.read_config(self.home)
        self.assertNotIn("agent_settings", config)
        self.assertNotIn(other["id"], config["model_routing"]["agents"])
        self.assertNotIn("target", config.get("budget", {}))

        deleted_task = request_json(f"/api/agents/{task['id']}", "DELETE")
        self.assertEqual(deleted_task["deleted"], task["id"])
        self.assertEqual(deleted_task["taskAgents"], [])
        self.assertIsNone(cfg.read_agent_record(self.home, task["id"]))
        self.assertFalse(cfg.agent_dir(self.home, task["id"]).exists())
        self.assertFalse(cfg.skill_dir(self.home, task["id"]).exists())

        busy_task = self.create_task(title="Busy task")
        running = cfg.running_path(self.home, busy_task["id"])
        running.parent.mkdir(parents=True, exist_ok=True)
        running.write_text("{}", encoding="utf-8")
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            request_json(f"/api/agents/{busy_task['id']}", "DELETE")
        self.assertEqual(ctx.exception.code, 400)
        self.assertIsNotNone(cfg.read_agent_record(self.home, busy_task["id"]))
        running.unlink()
        request_json(f"/api/agents/{busy_task['id']}", "DELETE")
        self.assertIsNone(cfg.read_agent_record(self.home, busy_task["id"]))

    def test_provider_model_catalog_limits_candidates_to_supported_models(self) -> None:
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        payload = {
            "object": "list",
            "data": [
                {"id": "supported-responses", "api_modes": ["responses", "chat_completions"]},
                {"id": "chat-only", "api_modes": ["chat_completions"]},
                {"id": "responses-only", "api_modes": ["responses"]},
            ],
        }

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args) -> None:
                pass

            def do_GET(self) -> None:  # noqa: N802
                if not self.path.endswith("/models"):
                    self.send_response(404)
                    self.end_headers()
                    return
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        port = server.server_address[1]
        cfg.write_config(
            self.home,
            {
                "model": "supported-responses",
                "provider": "openai-responses",
                "api_base": f"http://127.0.0.1:{port}/v1",
                "api_key_env": "MULTI_FREEHAND_TEST_CATALOG_KEY",
                "model_adapter": "abox",
                "model_routing": {
                    "version": 1,
                    "roles": {"chat": "responses-only", "task": "chat-only"},
                },
            },
        )
        os.environ["MULTI_FREEHAND_TEST_CATALOG_KEY"] = "test-key"
        self.addCleanup(os.environ.pop, "MULTI_FREEHAND_TEST_CATALOG_KEY", None)
        # 实例启用 ABox 的模型目录能力；此测试不启动工作台或选择运行后端。
        plugin_registry.set_plugin_enabled(self.home, "abox", True)
        viewer.clear_model_catalog_cache(self.home)
        self.assertEqual(viewer.model_candidates(self.home), ["supported-responses", "responses-only"])

    def test_web_viewer_agent_configuration_and_model_defaults(self) -> None:
        cfg.write_config(
            self.home,
            {
                "model": "global-model",
                "reasoning_effort": "medium",
                "model_routing": {
                    "version": 1,
                    "roles": {"chat": "chat-role-model", "task": "task-role-model"},
                    "agents": {},
                },
            },
        )
        chat = self.create_chat("local", "viewer", title="Local viewer")
        other = self.create_chat("local", "other", title="Other chat")
        done_task = self.create_task(title="Done task")
        open_task = self.create_task(title="Open task")
        now = time.time()
        cfg.append_jsonl(
            cfg.events_path(self.home, done_task["id"]),
            {"ts": now, "agent": f"agent:{done_task['id']}", "kind": "turn_start", "turn": 1},
        )
        cfg.append_jsonl(
            cfg.events_path(self.home, done_task["id"]),
            {"ts": now, "agent": f"agent:{done_task['id']}", "kind": "turn_end", "turn": 1, "status": "replied"},
        )
        cfg.append_jsonl(
            cfg.events_path(self.home, open_task["id"]),
            {"ts": now, "agent": f"agent:{open_task['id']}", "kind": "turn_start", "turn": 1},
        )
        server = start_viewer(self.home, 0, host="127.0.0.1", router=self.router)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_address[1]}"

        request_json = partial(request_viewer_json, base)

        workbench = request_json("/api/workbench")
        self.assertEqual(workbench["modelDefaults"]["chat"], "chat-role-model")
        self.assertEqual(workbench["modelDefaults"]["task"], "task-role-model")
        self.assertEqual(set(workbench["modelDefaults"]), {"chat", "task", "global"})
        self.assertNotIn("rootAgent", workbench)
        self.assertEqual(
            workbench["modelCandidates"],
            ["global-model", "chat-role-model", "task-role-model"],
        )
        chat_rows = {item["id"]: item for item in workbench["chatAgents"]}
        self.assertEqual(set(chat_rows), {chat["id"], other["id"]})
        self.assertEqual(chat_rows[chat["id"]]["model"], "chat-role-model")
        self.assertEqual(chat_rows[chat["id"]]["modelSource"], "role")
        self.assertEqual(chat_rows[chat["id"]]["reasoningEffort"], "medium")
        self.assertTrue(chat_rows[chat["id"]]["wakeEnabled"])
        task_rows = {item["id"]: item for item in workbench["taskAgents"]}
        self.assertEqual([item["id"] for item in workbench["taskAgents"]], [open_task["id"]])
        self.assertNotIn(done_task["id"], task_rows)
        self.assertTrue(task_rows[open_task["id"]]["unfinished"])
        self.assertEqual(task_rows[open_task["id"]]["model"], "task-role-model")

        updated = request_json(
            "/api/settings/model-defaults",
            "PUT",
            {"chat": "gpt-6.2-sol", "task": "gpt-5.6-luna"},
        )
        self.assertEqual(updated["modelDefaults"]["chat"], "gpt-6.2-sol")
        self.assertEqual(updated["modelDefaults"]["task"], "gpt-5.6-luna")
        config = cfg.read_config(self.home)
        self.assertEqual(
            config["model_routing"]["roles"],
            {"chat": "gpt-6.2-sol", "task": "gpt-5.6-luna"},
        )
        chat_rows = {item["id"]: item for item in updated["chatAgents"]}
        self.assertEqual(chat_rows[chat["id"]]["model"], "gpt-6.2-sol")
        self.assertEqual(chat_rows[chat["id"]]["modelSource"], "role")
        task_rows = {item["id"]: item for item in updated["taskAgents"]}
        self.assertEqual(task_rows[open_task["id"]]["model"], "gpt-5.6-luna")
        self.assertNotIn("rootAgent", updated)
        self.assertEqual(set(updated["modelDefaults"]), {"chat", "task", "global"})

        new_chat = self.create_chat("local", "newbie", title="New chat")
        new_chat_settings = cfg.agent_runtime_settings(self.home, new_chat["id"])
        self.assertEqual(new_chat_settings["model"], "gpt-6.2-sol")
        self.assertEqual(new_chat_settings["modelSource"], "role")
        new_task = self.create_task(title="New task")
        new_task_session = cfg.session_dir(self.home, new_task["id"])
        cfg.ensure_session_config(self.home, new_task_session, new_task["id"])
        task_config = json.loads((new_task_session / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(task_config["model"], "gpt-5.6-luna")

        task_updated = request_json(
            f"/api/agents/{open_task['id']}/settings",
            "PUT",
            {"model": "claude-sonnet-5-5", "reasoningEffort": "low"},
        )["agent"]
        self.assertEqual(task_updated["model"], "claude-sonnet-5-5")
        self.assertEqual(task_updated["reasoningEffort"], "low")
        chat_updated = request_json(
            f"/api/agents/{other['id']}/settings",
            "PUT",
            {"wakeEnabled": False},
        )["agent"]
        self.assertFalse(chat_updated["wakeEnabled"])
        config = cfg.read_config(self.home)
        self.assertEqual(
            config["model_routing"]["agents"],
            {open_task["id"]: "claude-sonnet-5-5"},
        )
        self.assertEqual(
            config["agent_settings"][open_task["id"]],
            {"reasoning_effort": "low"},
        )

        cleared = request_json(
            f"/api/agents/{open_task['id']}/settings",
            "PUT",
            {"model": ""},
        )["agent"]
        self.assertEqual(cleared["model"], "gpt-5.6-luna")
        self.assertEqual(cleared["modelSource"], "role")
        with self.assertRaises(ValueError):
            viewer.update_model_defaults(self.home, {"chat": "bad model"})
        with self.assertRaises(ValueError):
            viewer.update_model_defaults(self.home, {"global": "gpt-6.1-sol"})
        with self.assertRaises(ValueError):
            viewer.update_model_defaults(self.home, {})

    def test_runtime_config_refreshes_between_model_calls_and_in_workbench(self) -> None:
        chat = self.create_chat("local", "viewer", title="Local viewer")
        cfg.write_config(
            self.home,
            {
                "model": "initial-model",
                "reasoning_effort": "high",
                "context_window": 100000,
                "max_output_tokens": 4096,
                "compaction": {
                    "enabled": False,
                    "threshold_tokens": None,
                    "reserve_tokens": 16384,
                    "keep_recent_tokens": 20000,
                },
                "model_routing": {
                    "version": 1,
                    "roles": {"chat": "initial-model", "task": "initial-model"},
                    "agents": {},
                },
            },
        )
        seen: list[tuple] = []

        def first_step(agent):
            seen.append(
                (
                    "initial",
                    agent.cfg.get("model"),
                    agent.cfg.get("reasoning_effort"),
                    agent.cfg.get("context_window"),
                    agent.cfg.get("max_output_tokens"),
                )
            )
            updated = viewer.update_agent_settings(
                self.home,
                chat["id"],
                {"model": "ui-model", "reasoningEffort": "medium"},
            )
            self.assertEqual(updated["model"], "ui-model")
            return tool_step("bash", {"command": "printf ok"})

        def second_step(agent):
            seen.append(
                (
                    "after_ui",
                    agent.cfg.get("model"),
                    agent.cfg.get("reasoning_effort"),
                    agent.cfg.get("context_window"),
                    agent.cfg.get("max_output_tokens"),
                )
            )
            config = cfg.read_config(self.home)
            config["reasoning_effort"] = "low"
            config["context_window"] = 200000
            config["max_output_tokens"] = 2048
            config["compaction"] = {
                "enabled": True,
                "threshold_tokens": 8000,
                "reserve_tokens": 4096,
                "keep_recent_tokens": 2000,
            }
            config["model_routing"]["roles"]["chat"] = "agent-role-model"
            config["agent_settings"].pop(chat["id"], None)
            config["model_routing"]["agents"].pop(chat["id"], None)
            cfg.write_config(self.home, config)
            return tool_step("bash", {"command": "printf ok"})

        def third_step(agent):
            seen.append(
                (
                    "after_agent_edit",
                    agent.cfg.get("model"),
                    agent.cfg.get("reasoning_effort"),
                    agent.cfg.get("context_window"),
                    agent.cfg.get("max_output_tokens"),
                    agent.cfg.get("compaction"),
                )
            )
            return text_step("done")

        push_script(chat["id"], first_step, second_step, third_step)
        self.router.receive_external("local", "viewer", peer="viewer", text="hi")
        self.wait(chat["id"])
        self.assertEqual(seen[0], ("initial", "initial-model", "high", 100000, 4096))
        self.assertEqual(seen[1], ("after_ui", "ui-model", "medium", 100000, 4096))
        self.assertEqual(seen[2][:5], ("after_agent_edit", "agent-role-model", "low", 200000, 2048))
        self.assertTrue(seen[2][5]["enabled"])
        self.assertEqual(seen[2][5]["threshold_tokens"], 8000)

        session = cfg.session_dir(self.home, chat["id"])
        saved = json.loads((session / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["model"], "agent-role-model")
        self.assertEqual(saved["reasoning_effort"], "low")
        self.assertEqual(saved["context_window"], 200000)
        self.assertEqual(saved["max_output_tokens"], 2048)
        self.assertTrue(saved["compaction"]["enabled"])

        workbench = viewer.workbench(self.home, self.router, "viewer")
        self.assertEqual(workbench["modelDefaults"]["chat"], "agent-role-model")
        row = next(item for item in workbench["chatAgents"] if item["id"] == chat["id"])
        self.assertEqual(row["model"], "agent-role-model")
        self.assertEqual(row["modelSource"], "role")
        self.assertEqual(row["reasoningEffort"], "low")
        self.assertEqual(workbench["runtime"]["contextWindow"], 200000)
        self.assertEqual(workbench["runtime"]["maxOutputTokens"], 2048)
        self.assertTrue(workbench["runtime"]["compaction"]["enabled"])
        self.assertEqual(workbench["runtime"]["compaction"]["thresholdTokens"], 8000)

    def test_ensure_session_config_keeps_session_when_home_config_unreadable(self) -> None:
        chat = self.create_chat("local", "viewer")
        cfg.write_config(
            self.home,
            {
                "model": "valid-model",
                "model_routing": {
                    "version": 1,
                    "roles": {"chat": "valid-model"},
                    "agents": {},
                },
            },
        )
        session = cfg.session_dir(self.home, chat["id"])
        cfg.ensure_session_config(self.home, session, chat["id"])
        cfg.config_path(self.home).write_text("{broken", encoding="utf-8")
        cfg.ensure_session_config(self.home, session, chat["id"])
        saved = json.loads((session / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["model"], "valid-model")

    def test_router_budget_wake_skips_agents_not_participating(self) -> None:
        alpha = self.create_chat("local", "alpha")
        beta = self.create_chat("local", "beta")
        record = cfg.read_agent_record(self.home, alpha["id"])
        record["wake_enabled"] = False
        cfg.write_agent_record(self.home, record)
        cfg.write_config(
            self.home,
            {
                **cfg.read_config(self.home),
                "budget": {
                    "enabled": True,
                    "capYuan": 100,
                    "thresholdYuan": 80,
                    "intervalSeconds": 300,
                },
            },
        )
        push_script(beta["id"], text_step("noted wake"))
        delivered = self.router.poll_once(now_ms=1_000_000)
        self.wait(beta["id"])
        self.assertEqual(len(delivered), 1)
        self.assertEqual(delivered[0]["agent"], beta["id"])
        self.assertEqual(self.router.pending_agent_count(alpha["id"]), 0)

        config = cfg.read_config(self.home)
        config["budget"]["target"] = f"agent:{alpha['id']}"
        cfg.write_config(self.home, config)
        self.assertEqual(self.router.poll_once(now_ms=1_400_000), [])
        self.assertEqual(self.router.pending_agent_count(alpha["id"]), 0)

    def test_router_text_can_end_without_a_second_model_call(self) -> None:
        chat = self.create_chat("local", "idle")
        agent_id = chat["id"]
        record = cfg.read_agent_record(self.home, agent_id)
        record["wake_prompt"] = "Decide whether there is anything worth doing."
        cfg.write_agent_record(self.home, record)
        config = cfg.read_config(self.home)
        config["budget"] = {"enabled": True, "capYuan": 100, "thresholdYuan": 80,
                            "intervalSeconds": 300, "target": f"agent:{agent_id}"}
        cfg.write_config(self.home, config)
        seen = []
        start = int(time.time() * 1000) + 310_000
        for offset in range(3):
            push_script(agent_id, capture_step(seen, "Nothing new this time."),
                        capture_step(seen, "Unexpected forced continuation."))
            deliveries = self.router.poll_once(now_ms=start + offset * 301_000)
            self.assertEqual([row["agent"] for row in deliveries], [agent_id])
            self.wait(agent_id)
            self.assertEqual(len(seen), offset + 1)
            with SCRIPTS_LOCK:
                self.assertEqual(len(SCRIPTS[agent_id]), 1)
                SCRIPTS[agent_id].clear()
        events = events_of(self.home, agent_id)
        self.assertEqual([event["status"] for event in events if event["kind"] == "turn_end"], ["replied"] * 3)
        self.assertFalse(any(event["kind"] in {"tool_end", "work_action_nudge"} for event in events))

    def test_router_budget_wake_uses_agent_custom_prompt(self) -> None:
        custom = self.create_chat("local", "custom", title="Custom prompt chat")
        plain = self.create_chat("local", "plain", title="Default prompt chat")
        record = cfg.read_agent_record(self.home, custom["id"])
        record["wake_prompt"] = "只检查飞书频道的未读消息，没有就结束。"
        cfg.write_agent_record(self.home, record)
        cfg.write_config(
            self.home,
            {
                **cfg.read_config(self.home),
                "budget": {
                    "enabled": True,
                    "capYuan": 100,
                    "thresholdYuan": 80,
                    "intervalSeconds": 300,
                },
            },
        )
        push_script(custom["id"], text_step("noted wake"))
        push_script(plain["id"], text_step("noted wake"))

        config = cfg.read_config(self.home)
        config["budget"]["target"] = f"agent:{custom['id']}"
        cfg.write_config(self.home, config)
        delivered = self.router.poll_once(now_ms=2_000_000)
        self.wait(custom["id"])
        self.assertEqual(len(delivered), 1)
        self.assertEqual(delivered[0]["agent"], custom["id"])
        transcript = transcript_text(self.home, cfg.session_dir(self.home, custom["id"]))
        wake = [e for e in events_of(self.home, custom["id"]) if e["kind"] == "turn_start"][-1]["inputs"][0]
        self.assertEqual(wake["message"], {"text": "You are awake."})
        self.assertEqual(wake["attachment"]["recomand"], record["wake_prompt"])
        self.assertIn("You are awake.", transcript)
        self.assertNotIn(record["wake_prompt"], transcript)

        config["budget"]["target"] = f"agent:{plain['id']}"
        cfg.write_config(self.home, config)
        delivered = self.router.poll_once(now_ms=2_400_000)
        self.wait(plain["id"])
        self.assertEqual(len(delivered), 1)
        self.assertEqual(delivered[0]["agent"], plain["id"])
        wake = [e for e in events_of(self.home, plain["id"]) if e["kind"] == "turn_start"][-1]["inputs"][0]
        self.assertEqual(wake["message"], {"text": "You are awake."})
        self.assertEqual(wake["attachment"]["recomand"], "")

    def test_web_viewer_runtime_wake_and_compaction_settings(self) -> None:
        chat = self.create_chat("local", "viewer", title="Local viewer")
        other = self.create_chat("local", "other", title="Other chat")
        cfg.write_config(
            self.home,
            {
                "context_window": 100000,
                "max_output_tokens": 4096,
            },
        )
        server = start_viewer(self.home, 0, host="127.0.0.1", router=self.router)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_address[1]}"

        request_json = partial(request_viewer_json, base)

        workbench = request_json("/api/workbench")
        runtime = workbench["runtime"]
        self.assertTrue(runtime["wake"]["enabled"])
        self.assertEqual(runtime["wake"]["capYuan"], 100.0)
        self.assertEqual(runtime["wake"]["thresholdYuan"], 80.0)
        self.assertEqual(runtime["wake"]["intervalSeconds"], 300.0)
        self.assertEqual(runtime["pluginEvents"], {"retain": 10000})
        self.assertNotIn("normalIntervalSeconds", runtime["wake"])
        self.assertFalse(runtime["compaction"]["enabled"])
        self.assertEqual(runtime["compaction"]["reserveTokens"], 16384)
        self.assertEqual(runtime["contextWindow"], 100000)
        self.assertEqual(runtime["maxOutputTokens"], 4096)
        self.assertEqual(runtime["contextWarningPercent"], 50)
        self.assertEqual(runtime["taskArchiveGraceHours"], 24)
        self.assertEqual({item["id"] for item in workbench["chatAgents"]}, {chat["id"], other["id"]})

        updated = request_json(
            "/api/settings/runtime",
            "PUT",
            {
                "wake": {
                    "enabled": True,
                    "target": f"agent:{chat['id']}",
                    "capYuan": 50,
                    "refillYuanPerMinute": 0.5,
                    "thresholdYuan": 40,
                    "intervalSeconds": 600,
                },
                "compaction": {
                    "enabled": True,
                    "thresholdTokens": 8000,
                    "reserveTokens": 4096,
                    "keepRecentTokens": 2000,
                },
                "contextWindow": 128000,
                "maxOutputTokens": 2048,
                "contextWarningPercent": 70,
                "taskArchiveGraceHours": 12,
                "pluginEvents": {"retain": 500},
            },
        )["runtime"]
        self.assertTrue(updated["wake"]["enabled"])
        self.assertEqual(updated["pluginEvents"], {"retain": 500})
        self.assertEqual(request_json("/api/workbench")["runtime"]["pluginEvents"],
                         {"retain": 500})
        self.assertEqual(updated["wake"]["target"], f"agent:{chat['id']}")
        self.assertEqual(updated["wake"]["capYuan"], 50.0)
        self.assertEqual(updated["wake"]["refillYuanPerMinute"], 0.5)
        self.assertEqual(updated["wake"]["thresholdYuan"], 40.0)
        self.assertEqual(updated["wake"]["intervalSeconds"], 600.0)
        self.assertNotIn("highIntervalSeconds", updated["wake"])
        self.assertTrue(updated["compaction"]["enabled"])
        self.assertEqual(updated["compaction"]["thresholdTokens"], 8000)
        self.assertEqual(updated["compaction"]["reserveTokens"], 4096)
        self.assertEqual(updated["compaction"]["keepRecentTokens"], 2000)
        self.assertEqual(updated["contextWindow"], 128000)
        self.assertEqual(updated["maxOutputTokens"], 2048)
        self.assertEqual(updated["contextWarningPercent"], 70)
        self.assertEqual(updated["taskArchiveGraceHours"], 12)

        saved = cfg.read_config(self.home)
        self.assertEqual(saved["context_warning_percent"], 70)
        self.assertEqual(saved["task_archive_grace_hours"], 12)
        self.assertEqual(saved["budget"]["capYuan"], 50.0)
        self.assertEqual(saved["budget"]["thresholdYuan"], 40.0)
        self.assertEqual(saved["budget"]["intervalSeconds"], 600.0)
        self.assertEqual(saved["budget"]["target"], f"agent:{chat['id']}")
        self.assertEqual(
            saved["compaction"],
            {"enabled": True, "threshold_tokens": 8000, "reserve_tokens": 4096, "keep_recent_tokens": 2000},
        )
        settings = self.router._budget_settings()
        self.assertEqual(settings["capYuan"], 50.0)
        self.assertEqual(settings["thresholdYuan"], 40.0)
        self.assertEqual(settings["intervalSeconds"], 600.0)
        self.assertEqual(settings["target"], f"agent:{chat['id']}")
        session = cfg.session_dir(self.home, chat["id"])
        cfg.ensure_session_config(self.home, session, chat["id"])
        session_cfg = json.loads((session / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(session_cfg["compaction"]["threshold_tokens"], 8000)
        self.assertEqual(session_cfg["context_window"], 128000)

        cleared = request_json(
            "/api/settings/runtime",
            "PUT",
            {
                "wake": {"enabled": False, "target": ""},
                "compaction": {"enabled": False, "thresholdTokens": None},
                "contextWindow": None,
                "maxOutputTokens": None,
                "contextWarningPercent": None,
                "taskArchiveGraceHours": None,
            },
        )["runtime"]
        self.assertFalse(cleared["wake"]["enabled"])
        self.assertEqual(cleared["wake"]["target"], "")
        self.assertFalse(cleared["compaction"]["enabled"])
        self.assertIsNone(cleared["compaction"]["thresholdTokens"])
        self.assertIsNone(cleared["contextWindow"])
        self.assertIsNone(cleared["maxOutputTokens"])
        self.assertEqual(cleared["contextWarningPercent"], 50)
        self.assertEqual(cleared["taskArchiveGraceHours"], 24)
        saved = cfg.read_config(self.home)
        self.assertNotIn("target", saved["budget"])
        self.assertNotIn("context_window", saved)
        self.assertNotIn("max_output_tokens", saved)
        self.assertNotIn("context_warning_percent", saved)
        self.assertNotIn("task_archive_grace_hours", saved)

        with self.assertRaises(ValueError):
            viewer.update_runtime_settings(self.home, {"wake": {"capYuan": 0}})
        with self.assertRaises(ValueError):
            viewer.update_runtime_settings(self.home, {"wake": {"thresholdYuan": -0.01}})
        with self.assertRaises(ValueError):
            viewer.update_runtime_settings(self.home, {"wake": {"intervalSeconds": 0}})
        with self.assertRaises(ValueError):
            viewer.update_runtime_settings(self.home, {"wake": {"target": "channel:local:test-sender"}})
        with self.assertRaises(ValueError):
            viewer.update_runtime_settings(
                self.home,
                {"compaction": {"reserveTokens": -1}},
            )
        with self.assertRaises(ValueError):
            viewer.update_runtime_settings(self.home, {"contextWindow": 0})
        for bad_warning in (-1, 101, 50.5):
            with self.assertRaises(ValueError):
                viewer.update_runtime_settings(self.home, {"contextWarningPercent": bad_warning})
        for bad_grace in (-1, "12", True):
            with self.assertRaises(ValueError):
                viewer.update_runtime_settings(self.home, {"taskArchiveGraceHours": bad_grace})

    # ---- SSE error framing ---------------------------------------------------------------------------------------- #
    @staticmethod
    def _sse_lines(text: str):
        return [line.encode("utf-8") for line in text.split("\n")]

    def test_iter_sse_keeps_standard_events_and_bare_json(self) -> None:
        stream = (
            "event: response.created\n"
            'data: {"type":"response.created"}\n'
            "\n"
            '{"error":{"message":"forbidden","code":"-4399"}}\n'
            "event: error\n"
            "\n"
        )
        pairs = list(providers.iter_sse(self._sse_lines(stream)))
        self.assertEqual(pairs[0], ("response.created", '{"type":"response.created"}'))
        # The non-standard bare JSON line is retained and paired with the following error event.
        self.assertEqual(pairs[1][0], "error")
        self.assertIn("-4399", pairs[1][1])

    def test_read_stream_surfaces_bare_json_gateway_error(self) -> None:
        stream = (
            "event: response.created\n"
            'data: {"type":"response.created"}\n'
            "\n"
            '{"error":{"message":"resource blocked","code":"forbidden"},"code":"-4399"}\n'
            "event: error\n"
            "\n"
        )
        with self.assertRaises(providers.StreamFailure) as ctx:
            providers.read_stream(self._sse_lines(stream))
        self.assertEqual(ctx.exception.code, "-4399")
        self.assertIn("resource blocked", str(ctx.exception))

    def test_read_stream_surfaces_error_event_without_payload(self) -> None:
        stream = "event: error\n\n"
        with self.assertRaises(providers.StreamFailure):
            providers.read_stream(self._sse_lines(stream))

    def test_read_stream_completed_assembles_output_items(self) -> None:
        stream = (
            "event: response.created\n"
            'data: {"type":"response.created"}\n'
            "\n"
            "event: response.output_item.done\n"
            'data: {"type":"response.output_item.done","output_index":0,"item":{"type":"message","id":"i1"}}\n'
            "\n"
            "event: response.completed\n"
            'data: {"type":"response.completed","response":{"id":"r1","status":"completed"}}\n'
            "\n"
        )
        result = providers.read_stream(self._sse_lines(stream))
        self.assertEqual(result["id"], "r1")
        self.assertEqual(result["output"], [{"type": "message", "id": "i1"}])


if __name__ == "__main__":
    unittest.main()
