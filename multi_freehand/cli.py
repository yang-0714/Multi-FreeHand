"""Command line interface and local control server for Multi-FreeHand."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from .runtime import config as cfg, mcp, messages, plugin_registry, plugins, prompts, services


def _home() -> Path:
    return cfg.default_home()


def _url() -> str:
    return os.environ.get("MULTI_FREEHAND_URL") or f"http://127.0.0.1:{os.environ.get('MULTI_FREEHAND_PORT', '4319')}"


def _post(payload: dict[str, Any]) -> dict[str, Any]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        _url().rstrip("/") + "/command",
        data=data,
        headers={"content-type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return json.loads(response.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            detail = json.loads(raw).get("error") or raw
        except ValueError:
            detail = raw
        raise SystemExit(f"error: {detail}") from None
    except urllib.error.URLError as exc:
        raise SystemExit(
            f"error: cannot reach the multi-freehand server at {_url()} ({exc.reason}). Start it with `multi-freehand serve`."
        ) from None


def _json_arg(value: str | None, name: str) -> Any:
    if value is None:
        return None
    try:
        return json.loads(value)
    except json.JSONDecodeError as exc:
        raise SystemExit(f"error: --{name} must be valid JSON: {exc}") from None


def _actor() -> str:
    return os.environ.get("MULTI_FREEHAND_AGENT") or ""


def _json_print(value: Any) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2))


# ---- commands ---------------------------------------------------------------------------------------------------- #
def cmd_init(_args: argparse.Namespace) -> int:
    home = _home()
    cfg.ensure_layout(home)
    plugins.install_bin_shims(home)
    prompts.write_system_prompt(home)
    print(
        json.dumps(
            {"home": str(home), "url": _url()},
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    services.run_runtime(_home(), args.host, args.port, watch_web=args.watch_web)
    return 0


def cmd_web(args: argparse.Namespace) -> int:
    home = _home()
    config = cfg.read_config(home).get("visualization") or {}
    port = args.port if args.port is not None else int(config.get("port", 8812))
    if not 1 <= port <= 65535 or not 1 <= args.runtime_port <= 65535:
        raise SystemExit("web and runtime ports must be between 1 and 65535")
    services.run_web(home, port, args.runtime_port, management_only=args.management_only)
    return 0


def cmd_status(_args: argparse.Namespace) -> int:
    _json_print(_post({"action": "status"}))
    return 0


def cmd_memory(args: argparse.Namespace) -> int:
    if args.operation in ("store", "patterns", "cases"):
        payload = {"action": "memory_" + args.operation, "text": args.text}
    elif args.operation == "forget":
        payload = {"action": "memory_forget", "id": args.id}
    elif args.operation == "search":
        payload = {"action": "memory_search", "query": args.query}
    elif args.operation == "replace":
        payload = {"action": "memory_replace", "old": args.old, "new": args.new}
    else:
        payload = {"action": "memory_" + args.operation, "input": args.input, "tool_result": args.tool_result}
        if args.operation == "add":
            payload["output"] = args.output
    _json_print(_post(payload))
    return 0


def cmd_agent_list(_args: argparse.Namespace) -> int:
    _json_print({"agents": cfg.list_agent_records(_home())})
    return 0


def cmd_agent_show(args: argparse.Namespace) -> int:
    record = cfg.read_agent_record(_home(), args.id)
    if record is None:
        raise SystemExit(f"error: unknown agent: {args.id}")
    _json_print({"agent": record})
    return 0


def cmd_agent_create(args: argparse.Namespace) -> int:
    payload: dict[str, Any] = {"action": "agent_create", "kind": args.kind}
    actor = _actor()
    if actor:
        payload["actor"] = actor
    if args.title:
        payload["title"] = args.title
    if args.kind == "task":
        if args.id:
            payload["task_id"] = args.id
        if args.skill_file:
            path = Path(args.skill_file)
            if not path.exists():
                raise SystemExit(f"error: skill file not found: {args.skill_file}")
            payload["skill"] = path.read_text(encoding="utf-8")
        elif args.skill is not None:
            payload["skill"] = args.skill
    else:
        if not args.channel or not args.account:
            raise SystemExit("error: --channel and --account are required for a Chat agent")
        payload["channel"] = args.channel
        payload["account"] = args.account
    _json_print(_post(payload))
    return 0


def cmd_message_send(args: argparse.Namespace) -> int:
    source = args.source or os.environ.get("MULTI_FREEHAND_AGENT")
    if not source:
        raise SystemExit("error: --source is required")
    envelope: dict[str, Any] = {
        "source": source,
        "target": args.target,
        "description": args.description,
    }
    for key in ("message", "attachment", "expect"):
        value = _json_arg(getattr(args, key), key)
        if value is not None:
            envelope[key] = value
    if args.delivery:
        envelope["delivery"] = args.delivery
    if args.delay_s is not None:
        envelope["delay_s"] = args.delay_s
    if args.timeout_s is not None:
        envelope["timeout_s"] = args.timeout_s
    _json_print(_post({"action": "message_send", "envelope": envelope}))
    return 0


def cmd_channel_receive(args: argparse.Namespace) -> int:
    payload: dict[str, Any] = {
        "action": "channel_receive",
        "channel": args.channel,
        "account": args.account,
    }
    if args.peer:
        payload["peer"] = args.peer
    if args.message is not None:
        payload["message"] = _json_arg(args.message, "message")
    elif args.text:
        payload["text"] = " ".join(args.text)
    else:
        raise SystemExit("error: provide text or --message")
    for key in ("attachment", "expect"):
        value = _json_arg(getattr(args, key), key)
        if value is not None:
            payload[key] = value
    if args.delivery:
        payload["delivery"] = args.delivery
    _json_print(_post(payload))
    return 0


def cmd_plugins(_args: argparse.Namespace) -> int:
    home = _home()
    try:
        registered = plugin_registry.list_plugins(home)
    except plugin_registry.PluginError as exc:
        raise SystemExit(f"error: {exc}") from None
    if not registered:
        print("No plugins are registered.")
        return 0
    for plugin in registered:
        line = f"{plugin['id']}  [{plugin['kind']}]  {plugin['description']}".rstrip()
        print(line)
    return 0


def cmd_plugin_run(args: argparse.Namespace) -> int:
    if not args.name or args.name in ("-h", "--help"):
        cmd_plugins(args)
        return 0
    home = _home()
    try:
        return plugins.exec_cli(
            home,
            args.name,
            list(args.args or []),
            agent=os.environ.get("MULTI_FREEHAND_AGENT"),
            url=_url(),
        )
    except plugin_registry.PluginError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


def cmd_agent_events(args: argparse.Namespace) -> int:
    path = cfg.events_path(_home(), args.id)
    if not path.exists():
        return 0
    lines = path.read_text(encoding="utf-8").splitlines()
    for line in lines[-args.lines:]:
        print(line)
    return 0


def cmd_mcp(args: argparse.Namespace) -> int:
    """MCP servers: list, add, remove; `tools` and `call` reach a server from bash."""
    home = _home()
    os.environ["MULTI_FREEHAND_HOME"] = str(home)
    settings = cfg.read_config(home)
    raw = settings.get("mcp_servers") if isinstance(settings.get("mcp_servers"), dict) else {}
    known = mcp.servers(settings)
    action = args.action or "list"
    if action == "list":
        for name, spec in known.items():
            tag = " (persistent)" if spec.get("persistent") else ""
            print(f"{name}  {mcp.describe(spec)}{tag}")
        if not known:
            print(
                "No MCP servers. Add one with `multi-freehand mcp add NAME -- COMMAND [ARGS...]` or "
                "`multi-freehand mcp add NAME --url URL`."
            )
        return 0
    if action == "add":
        pairs: dict[str, dict[str, str]] = {}
        for kind, items in (("env", args.env), ("headers", args.header)):
            bad = [i for i in items if "=" not in i]
            if bad:
                print(f"{bad[0]!r} is not NAME=VALUE.", file=sys.stderr)
                return 2
            pairs[kind] = dict(i.split("=", 1) for i in items)
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", args.server):
            print("A server's name is letters, digits, `_`, `.` and `-`.", file=sys.stderr)
            return 2
        if bool(args.url) == bool(args.argv):
            print(
                "Give either --url URL or, after `--`, the command that starts the server.",
                file=sys.stderr,
            )
            return 2
        spec: dict[str, Any]
        if args.url:
            spec = {"url": args.url, **({"headers": pairs["headers"]} if pairs["headers"] else {})}
        else:
            spec = {
                "command": args.argv[0],
                "args": args.argv[1:],
                **({"env": pairs["env"]} if pairs["env"] else {}),
                **({"persistent": True} if getattr(args, "persistent", False) else {}),
            }
        cfg.write_config(home, {**settings, "mcp_servers": {**raw, args.server: spec}})
        print(
            f"Added {args.server}: {mcp.describe(spec)}\nNew turns are told about it; "
            f"`multi-freehand mcp tools {args.server}` checks that it answers."
        )
        return 0
    if action == "remove":
        if args.server not in raw:
            print(f"No MCP server is called {args.server!r}.", file=sys.stderr)
            return 1
        cfg.write_config(
            home, {**settings, "mcp_servers": {k: v for k, v in raw.items() if k != args.server}}
        )
        print(f"Removed {args.server}.")
        return 0
    spec = known.get(args.server)
    if spec is None:
        print(
            f"No MCP server is called {args.server!r}"
            + (f"; there are: {', '.join(known)}." if known else "; none is set up (`multi-freehand mcp add`)."),
            file=sys.stderr,
        )
        return 2
    if action == "_daemon":
        return mcp.serve_daemon(args.server, spec)
    try:
        if action == "call":
            text = sys.stdin.read() if args.arguments == "-" else args.arguments
            try:
                arguments = json.loads(text or "{}")
            except ValueError as exc:
                print(f"The arguments are not valid JSON ({exc}).", file=sys.stderr)
                return 2
            if not isinstance(arguments, dict):
                print("The arguments must be a JSON object, e.g. '{\"path\": \"README.md\"}'.", file=sys.stderr)
                return 2
        with mcp.open_client(args.server, spec, timeout=args.timeout) as client:
            if action == "call":
                result = client.call(args.tool, arguments)
                print(mcp.result_text(result))
                return 1 if result.get("isError") else 0
            tools = client.tools()
            if args.json:
                print(json.dumps(tools, ensure_ascii=False, indent=1))
            elif args.tool:
                tool = next((t for t in tools if t["name"] == args.tool), None)
                if tool is None:
                    print(
                        f"{args.server} has no tool {args.tool!r}; it has: "
                        f"{', '.join(t['name'] for t in tools)}.",
                        file=sys.stderr,
                    )
                    return 1
                print(
                    f"{tool['name']}\n{str(tool.get('description') or '').strip()}\n\nInput schema:\n"
                    + json.dumps(tool.get("inputSchema") or {}, ensure_ascii=False, indent=1)
                )
            else:
                for t in tools:
                    first = (str(t.get("description") or "").strip().splitlines() or [""])[0]
                    print(f"{t['name']}  {first[:160]}")
                if not tools:
                    print(f"{args.server} offers no tools.")
    except mcp.McpError as exc:
        print(f"{args.server}: {exc}", file=sys.stderr)
        return 1
    return 0


# ---- parser ------------------------------------------------------------------------------------------------------ #
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="multi-freehand", description="Multi-FreeHand agents on the FreeHand runtime")
    parser.add_argument("--home", help="Multi-FreeHand home directory (default: $MULTI_FREEHAND_HOME or .multi-freehand)")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("init", help="initialize the home directory")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("serve", help="run the local control server and Router")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=int(os.environ.get("MULTI_FREEHAND_PORT", "4319")))
    p.set_defaults(func=cmd_serve)
    p.add_argument("--watch-web", action="store_true", help=argparse.SUPPRESS)

    p = sub.add_parser("web", help="serve the workbench without starting the local runtime")
    p.add_argument("--management-only", action="store_true", help="serve this instance without selecting a backend")
    p.add_argument("--port", type=int, help="workbench port (default: visualization.port or 8812)")
    p.add_argument("--runtime-port", type=int, default=int(os.environ.get("MULTI_FREEHAND_PORT", "4319")))
    p.set_defaults(func=cmd_web)

    p = sub.add_parser("status", help="show agents and inbox status")
    p.set_defaults(func=cmd_status)

    mem = sub.add_parser("memory", help="store and recall content or learn next actions")
    ops = mem.add_subparsers(dest="operation", required=True)
    p = ops.add_parser("cases", help="recall comparable stored transitions for a situation")
    p.add_argument("text", help="the decision and its circumstances")
    p.set_defaults(func=cmd_memory)
    p = ops.add_parser("patterns", help="find stored behavior patterns containing literal text")
    p.add_argument("text", help="substring of the action, observation or next action")
    p.set_defaults(func=cmd_memory)
    p = ops.add_parser("forget", help="delete all samples of one exact behavior pattern")
    p.add_argument("id", type=int, help="pattern id returned by memory patterns")
    p.set_defaults(func=cmd_memory)
    p = ops.add_parser("store", help="save a text entry to instance content memory")
    p.add_argument("text", help="original text to remember")
    p.set_defaults(func=cmd_memory)
    p = ops.add_parser("search", help="retrieve explicitly stored text by semantic similarity")
    p.add_argument("query", help="text or natural-language question")
    p.set_defaults(func=cmd_memory)
    p = ops.add_parser("replace", help="replace exact content memory text; does not modify behavior")
    p.add_argument("old", nargs="+", help="one or more complete stored texts returned by search")
    p.add_argument("new", help="corrected original text")
    p.set_defaults(func=cmd_memory)
    for op, help_text in (("add", "store one transition"), ("query", "recall possible next actions")):
        p = ops.add_parser(op, help=help_text)
        p.add_argument("input", help="action description")
        p.add_argument("tool_result", help="observation after the action")
        if op == "add":
            p.add_argument("output", help="next action description, or finish")
        p.set_defaults(func=cmd_memory)

    agent = sub.add_parser("agent", help="inspect or create agents")
    agent_sub = agent.add_subparsers(dest="agent_command", required=True)

    p = agent_sub.add_parser("list", help="list agents")
    p.set_defaults(func=cmd_agent_list)

    p = agent_sub.add_parser("show", help="show one agent record")
    p.add_argument("id")
    p.set_defaults(func=cmd_agent_show)

    p = agent_sub.add_parser("create", help="create a Task agent (Chat only) or a Chat agent")
    p.add_argument("kind", choices=["task", "chat"])
    p.add_argument("--title", help="positioning/title for the agent")
    p.add_argument("--id", help="task agent id (default: next task-N)")
    p.add_argument("--skill", help="initial SKILL.md content for a Task agent")
    p.add_argument("--skill-file", help="read the Task skill from this file")
    p.add_argument("--channel", help="Chat channel name")
    p.add_argument("--account", help="Chat channel account")
    p.set_defaults(func=cmd_agent_create)

    p = agent_sub.add_parser("events", help="show recent events of an agent")
    p.add_argument("id")
    p.add_argument("--lines", type=int, default=50)
    p.set_defaults(func=cmd_agent_events)

    msg = sub.add_parser("message", help="send a message")
    msg_sub = msg.add_subparsers(dest="message_command", required=True)
    p = msg_sub.add_parser("send", help="send a message envelope")
    p.add_argument("--source", help="sender address (default: $MULTI_FREEHAND_AGENT)")
    p.add_argument("--target", required=True, help="target agent or channel address")
    p.add_argument("--description", required=True, help="short description of this message's purpose")
    p.add_argument("--message", help="persistent message map as JSON")
    p.add_argument("--attachment", help="current-turn attachment map as JSON")
    p.add_argument("--expect", help="reply expectation map as JSON")
    p.add_argument("--delivery", choices=list(messages.DELIVERIES))
    p.add_argument(
        "--timeout-s", dest="timeout_s", type=float,
        help="optional timeout in seconds starting after delay_s expires; sends a message_timeout receipt on expiry",
    )
    p.add_argument(
        "--delay-s", dest="delay_s", type=float, help="optional delay in seconds before delivery, for scheduled reminders"
    )
    p.set_defaults(func=cmd_message_send)

    ch = sub.add_parser("channel", help="channel boundary commands")
    ch_sub = ch.add_subparsers(dest="channel_command", required=True)
    p = ch_sub.add_parser("receive", help="deliver an external channel message to its Chat")
    p.add_argument("--channel", required=True)
    p.add_argument("--account", required=True)
    p.add_argument("--peer")
    p.add_argument("--text", nargs="*")
    p.add_argument("--message", help="message map as JSON (alternative to --text)")
    p.add_argument("--attachment", help="attachment map as JSON")
    p.add_argument("--expect", help="expect map as JSON")
    p.add_argument("--delivery", choices=list(messages.DELIVERIES))
    p.set_defaults(func=cmd_channel_receive)

    p = sub.add_parser("plugins", help="list plugins from the repository and <home>/plugins")
    p.set_defaults(func=cmd_plugins)

    p = sub.add_parser("plugin", help="run a registered plugin's CLI: `plugin NAME [ARGS...]`", add_help=False)
    p.add_argument("name", nargs="?")
    p.add_argument("args", nargs=argparse.REMAINDER)
    p.set_defaults(func=cmd_plugin_run)

    p = sub.add_parser("mcp", help="MCP servers: list, add, remove; `tools` and `call` reach one from bash")
    p.set_defaults(func=cmd_mcp)
    m = p.add_subparsers(dest="action")
    m.add_parser("list", help="the servers in config.json")
    a = m.add_parser("add", help="add a server: `add NAME -- COMMAND [ARGS...]` or `add NAME --url URL`")
    a.add_argument("server", metavar="NAME")
    a.add_argument("--url", help="a server reached over HTTP")
    a.add_argument("--header", action="append", default=[], metavar="NAME=VALUE",
                   help="a header for --url; ${VAR} is taken from the environment at each call")
    a.add_argument("--env", action="append", default=[], metavar="NAME=VALUE",
                   help="a variable for the server's process; ${VAR} is taken from the environment at each call")
    a.add_argument("--persistent", action="store_true",
                   help="keep a stdio server running in the background across calls (idle timeout 5 min)")
    a.add_argument("argv", nargs="*", metavar="COMMAND", help="after `--`: the command that starts the server")
    m.add_parser("remove", help="remove a server").add_argument("server", metavar="NAME")
    d_mcp = m.add_parser("_daemon", help=argparse.SUPPRESS)
    d_mcp.add_argument("server", metavar="NAME")
    t = m.add_parser("tools", help="a server's tools; with a tool's name, its description and input schema")
    t.add_argument("server", metavar="NAME")
    t.add_argument("tool", nargs="?")
    t.add_argument("--json", action="store_true", help="every tool with its schema, as JSON")
    c = m.add_parser("call", help="call a tool: `call NAME TOOL '{\"key\": \"value\"}'` (`-` reads JSON from stdin)")
    c.add_argument("server", metavar="NAME")
    c.add_argument("tool")
    c.add_argument("arguments", nargs="?", default="{}")
    for x in (t, c):
        x.add_argument("--timeout", type=float, default=120.0, help="seconds to wait for the server (default 120)")
    return parser


def parse(parser: argparse.ArgumentParser, argv: list[str]) -> argparse.Namespace:
    """`mcp add NAME -- COMMAND ...`: take the server command off before argparse sees `--`."""
    cut = argv.index("--") if "--" in argv else -1
    if cut > 0 and "mcp" in argv[:cut]:
        args = parser.parse_args(argv[:cut])
        if getattr(args, "action", None) == "add":
            args.argv = argv[cut + 1:]
            return args
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    from .runtime.platform_compat import configure_stdio
    configure_stdio()
    parser = build_parser()
    args = parse(parser, list(sys.argv[1:] if argv is None else argv))
    if getattr(args, "home", None):
        os.environ["MULTI_FREEHAND_HOME"] = str(Path(args.home).expanduser().resolve())
    return int(args.func(args) or 0)
