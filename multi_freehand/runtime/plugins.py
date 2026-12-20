"""运行插件 CLI、调用扩展钩子，并安装内置插件。"""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from . import config as cfg, plugin_registry, plugin_settings

REPO_ROOT = Path(__file__).resolve().parents[2]
BUNDLED_PLUGINS_ROOT = REPO_ROOT / "plugins"


def _single_line(value: Any) -> str:
    text = value.strip() if isinstance(value, str) else ""
    if not text or "\n" in text or "\r" in text:
        return ""
    return text


def account_info(home: Path, channel: str, account: str) -> dict[str, Any] | None:
    """Run a channel plugin's account hook to read platform account information."""
    plugin = plugin_registry.get_plugin(home, channel)
    if plugin is None or not plugin.get("enabled", True):
        return None
    command = plugin.get("account")
    if not command:
        return None
    payload = {"channel": channel, "account": account}
    try:
        proc = subprocess.run(
            _resolve_argv(command),
            cwd=str(plugin["path"]),
            env=_env(home),
            input=json.dumps(payload, ensure_ascii=False),
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    try:
        output = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError:
        return None
    return output if isinstance(output, dict) else None


def _account_title(config: Any, account: str) -> str:
    accounts = config.get("accounts") if isinstance(config, dict) else None
    item = accounts.get(account) if isinstance(accounts, dict) else None
    return _single_line(item.get("title")) if isinstance(item, dict) else ""


def _init_hook(home: Path, plugin: dict, field: str, payload: dict) -> None:
    command = plugin.get(field)
    if not command:
        return
    try:
        proc = subprocess.run(_resolve_argv(command), cwd=plugin["path"],
                              env=_env(home, agent=payload.get("agent", {}).get("address")),
                              input=json.dumps(payload), capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise plugin_registry.PluginError(f"{plugin['id']} {field}: {exc}") from None
    if proc.returncode:
        raise plugin_registry.PluginError(f"{plugin['id']} {field}: {proc.stderr.strip()}")


def init_plugin(home: Path, plugin: dict) -> None:
    _init_hook(home, plugin, "pluginInit", {"plugin": plugin["id"], "pluginDir": str(plugin["path"].resolve())})


def init_agent(home: Path, record: dict, *, only: dict | None = None) -> None:
    agent_id = record["id"]
    payload = {"agent_id": agent_id, "agent": {**record, "address": "agent:" + agent_id}}
    state = cfg.state_dir(home, agent_id)
    state.mkdir(parents=True, exist_ok=True)
    for plugin in ([only] if only else plugin_registry.list_plugins(home)):
        if plugin["enabled"]:
            _init_hook(home, plugin, "agentInit", {**payload, "agentDir": str(cfg.agent_dir(home, agent_id).resolve())})
            _init_hook(home, plugin, "agentStateInit", {**payload, "stateDir": str(state.resolve())})


def chat_title(home: Path, channel: str, account: str, title: str | None = None) -> str:
    if channel == "local":
        return (title or "").strip() or ("Local:default" if account == "default" else f"local:{account}")
    plugin = plugin_registry.get_plugin(home, channel)
    configured = default = ""
    if plugin is not None:
        configured = _account_title(plugin_settings.read(home, plugin), account)
        default = _account_title(plugin_settings.defaults(plugin_settings.schema(plugin)), account)
    if configured and configured != default:
        return configured
    info = account_info(home, channel, account)
    if isinstance(info, dict):
        fetched = _single_line(info.get("title"))
        if fetched:
            return fetched
    if isinstance(title, str) and title.strip():
        return title
    if configured:
        return configured
    if plugin is not None and isinstance(plugin.get("channel"), dict):
        schema = plugin_settings.schema(plugin)
        label = _single_line(schema.get("title")) if isinstance(schema, dict) else ""
        label = label or _single_line(plugin["channel"].get("label"))
        if label:
            return f"{label}:{account}"
    return f"{channel}:{account}"


def adapt_model_request(home: Path, name: str, request: dict[str, Any]) -> dict[str, Any]:
    """Run the named plugin's modelAdapter command with {body, headers, session}; return adapted body/headers."""
    plugin = plugin_registry.require_plugin(home, name)
    command = plugin.get("modelAdapter")
    if not command:
        raise plugin_registry.PluginError(f"plugin {name} does not define a modelAdapter")
    try:
        proc = subprocess.run(
            _resolve_argv(command),
            cwd=str(plugin["path"]),
            env=_env(home, url=os.environ.get("MULTI_FREEHAND_URL")),
            input=json.dumps(request, ensure_ascii=False),
            capture_output=True,
            text=True,
        )
    except OSError as exc:
        raise plugin_registry.PluginError(f"cannot run modelAdapter for {name}: {exc}") from None
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise plugin_registry.PluginError(f"modelAdapter {name} failed (exit {proc.returncode})" + (f": {detail}" if detail else ""))
    try:
        output = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise plugin_registry.PluginError(f"invalid modelAdapter output for {name}: {exc}") from None
    if (
        not isinstance(output, dict)
        or not isinstance(output.get("body"), dict)
        or not isinstance(output.get("headers"), dict)
        or any(not isinstance(value, str) for value in output["headers"].values())
    ):
        raise plugin_registry.PluginError(f"invalid modelAdapter output for {name}")
    return {"body": output["body"], "headers": output["headers"]}


def model_catalog(home: Path, name: str, request: dict[str, Any] | None = None) -> list[str] | None:
    """Run a plugin's modelCatalog command and return supported model ids, or None when unavailable."""
    plugin = plugin_registry.get_plugin(home, name)
    if plugin is None or not plugin.get("enabled", True):
        return None
    command = plugin.get("modelCatalog")
    if not command:
        return None
    try:
        proc = subprocess.run(
            _resolve_argv(command),
            cwd=str(plugin["path"]),
            env=_env(home, url=os.environ.get("MULTI_FREEHAND_URL")),
            input=json.dumps(request or {}, ensure_ascii=False),
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    try:
        output = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError:
        return None
    raw = output.get("models") if isinstance(output, dict) else output
    if not isinstance(raw, list):
        return None
    models: list[str] = []
    seen: set[str] = set()
    for item in raw:
        value = item.get("id") if isinstance(item, dict) else item
        model = cfg._model_name(value)
        if model and model not in seen:
            seen.add(model)
            models.append(model)
    return models


def _agent_hook_outputs(
    home: Path,
    record: dict[str, Any],
    field: str,
    url: str | None = None,
) -> tuple[dict[str, str], list[tuple[str, str]]]:
    outputs: dict[str, str] = {}
    errors: list[tuple[str, str]] = []
    try:
        registered = plugin_registry.list_plugins(home)
    except plugin_registry.PluginError as exc:
        return {}, [("plugins", str(exc))]
    agent = {**record, "address": f"agent:{record.get('id')}"}
    input_text = json.dumps({"agent": agent}, ensure_ascii=False)
    for plugin in registered:
        if not plugin.get("enabled", True):
            continue
        command = plugin.get(field)
        if not command:
            continue
        try:
            proc = subprocess.run(
                _resolve_argv(command),
                cwd=str(plugin["path"]),
                env=_env(home, agent=agent["address"], url=url),
                input=input_text,
                capture_output=True,
                text=True,
                timeout=30,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            errors.append((plugin["id"], f"{exc.__class__.__name__}: {exc}"))
            continue
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip()
            errors.append(
                (plugin["id"], f"{field} failed (exit {proc.returncode})" + (f": {detail}" if detail else ""))
            )
            continue
        raw = proc.stdout.strip()
        if raw:
            outputs[plugin["id"]] = raw
        else:
            # An enabled prefix hook that exits successfully without a value is
            # still an unavailable contribution.  Keep the detail internal and
            # let the caller expose only a fixed, safe category.
            errors.append((plugin["id"], f"{field} returned empty output"))
    return outputs, errors


def collect_facts(home: Path, record: dict[str, Any], *, url: str | None = None) -> tuple[dict[str, Any], list[tuple[str, str]]]:
    outputs, errors = _agent_hook_outputs(home, record, "facts", url)
    facts: dict[str, Any] = {}
    for plugin_id, raw in outputs.items():
        try:
            value: Any = json.loads(raw)
        except json.JSONDecodeError:
            value = raw
        if value is not None:
            facts[plugin_id] = value
    return facts, errors


TURN_PREFIX_HOOKS = {"chat": "chatTurnPrefix", "task": "taskTurnPrefix"}


def _hook_error_category(detail: str) -> str:
    """Reduce hook failures to a model-safe, non-sensitive category."""
    text = str(detail).lower()
    if "timeout" in text:
        return "timeout"
    if "empty output" in text:
        return "empty_output"
    if "failed (exit" in text:
        return "nonzero_exit"
    return "unavailable"


def _hook_error_notice(field: str, errors: list[tuple[str, str]]) -> str:
    categories = sorted({(plugin_id, _hook_error_category(detail)) for plugin_id, detail in errors})
    lines = [
        "## growth_context_unavailable",
        f"{field} 插件上下文未完整提供；不要把缺失内容当作已知事实。",
        "仅记录安全分类，原始错误不会进入模型上下文：",
    ]
    lines.extend(f"- {plugin_id}: {category}" for plugin_id, category in categories)
    return "\n".join(lines)


def turn_prefix_contribution_receipts(home: Path, record: dict[str, Any], kind: str) -> tuple[list[str], list[dict[str, Any]]]:
    """Run prefix hooks once and return contributions plus hash-only provenance."""
    hook = TURN_PREFIX_HOOKS[kind]
    outputs, errors = _agent_hook_outputs(home, record, hook)
    error_ids = {plugin_id for plugin_id, _ in errors}
    try:
        registered = plugin_registry.list_plugins(home)
    except plugin_registry.PluginError:
        registered = []
    receipts: list[dict[str, Any]] = []
    for plugin in registered:
        if not plugin.get("enabled", True) or not plugin.get(hook):
            continue
        plugin_id = str(plugin.get("id") or "")
        manifest_hash = None
        try:
            manifest_hash = hashlib.sha256((Path(plugin["path"]) / "plugin.json").read_bytes()).hexdigest()
        except (OSError, KeyError, TypeError):
            pass
        raw = outputs.get(plugin_id)
        item: dict[str, Any] = {
            "hookId": f"{plugin_id}.{hook}",
            "sourceRevisionSha256": manifest_hash,
            "status": "error" if plugin_id in error_ids else "selected" if raw else "empty",
        }
        if raw:
            item.update({"contributionSha256": hashlib.sha256(raw.encode("utf-8")).hexdigest(), "chars": len(raw)})
        receipts.append(item)
    contributions = [value for value in outputs.values() if value]
    if errors:
        contributions.append(_hook_error_notice(hook, errors))
    return contributions, receipts


def turn_prefix_contributions(home: Path, record: dict[str, Any], kind: str) -> list[str]:
    """Run prefix hooks and expose only a safe notice when a contribution fails."""
    contributions, _ = turn_prefix_contribution_receipts(home, record, kind)
    return contributions


def _copy_plugin_tree(source: Path, target: Path) -> None:
    shutil.copytree(
        source,
        target,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "state"),
    )


def install_bundled(home: Path) -> None:
    """Install bundled plugins into <home>/plugins without overwriting existing plugin directories."""
    if not BUNDLED_PLUGINS_ROOT.exists():
        return
    plugins_root = Path(home) / "plugins"
    plugins_root.mkdir(parents=True, exist_ok=True)
    shared_source = BUNDLED_PLUGINS_ROOT / "_shared"
    if shared_source.is_dir() and not (plugins_root / "_shared").exists():
        _copy_plugin_tree(shared_source, plugins_root / "_shared")
    installed = {p['id']: p for p in plugin_registry.list_plugins(home)}
    for plugin in plugin_registry.discover(BUNDLED_PLUGINS_ROOT):
        target = plugins_root / plugin["relative"]
        if plugin['id'] in installed and installed[plugin['id']]['path'] != target:
            raise ValueError(f"Plugin {plugin['id']} already exists at {installed[plugin['id']]['path']}; "
                             f"move it outside plugins/ before installing {target}")
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            _copy_plugin_tree(plugin["path"], target)

    for plugin in plugin_registry.list_plugins(home):
        if plugin["enabled"]:
            init_plugin(home, plugin)
    install_bin_shims(home)


def _resolve_argv(command: list[str]) -> list[str]:
    argv = list(command)
    if argv[0] in ("python", "python3"):
        argv[0] = sys.executable
    return argv


def _bin_command(plugin: dict[str, Any], command: list[str]) -> list[str]:
    plugin_dir = Path(plugin["path"])
    argv: list[str] = []
    for arg in command:
        if arg in ("python", "python3"):
            argv.append(sys.executable)
        elif not os.path.isabs(arg) and (plugin_dir / arg).exists():
            argv.append(str((plugin_dir / arg).resolve()))
        else:
            argv.append(arg)
    return argv


def install_bin_shims(home: Path) -> None:
    """Install executable shims for plugin-declared bin commands under <home>/bin."""
    home = Path(home)
    bin_dir = home / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    for plugin in plugin_registry.list_plugins(home):
        if not plugin.get("enabled", True):
            continue
        for name, command in (plugin.get("bin") or {}).items():
            target = bin_dir / name
            argv = _bin_command(plugin, command)
            script = (
                "#!/bin/sh\n"
                f"export MULTI_FREEHAND_CLI_SHIM={shlex.quote(str(target))}\n"
                f'export PYTHONPATH={shlex.quote(str(REPO_ROOT))}"${{PYTHONPATH:+:${{PYTHONPATH}}}}"\n'
                f"exec {' '.join(shlex.quote(arg) for arg in argv)} \"$@\"\n"
            )
            if target.is_symlink():
                target.unlink()
            if not target.exists() or target.read_text(encoding="utf-8") != script:
                target.write_text(script, encoding="utf-8")
            target.chmod(0o755)


def _argv(plugin: dict[str, Any]) -> list[str]:
    return _resolve_argv(plugin["cli"])


def _env(
    home: Path,
    *,
    agent: str | None = None,
    url: str | None = None,
    turn: Any = None,
) -> dict[str, str]:
    env = dict(os.environ)
    env["MULTI_FREEHAND_HOME"] = str(home)
    env["PATH"] = str(Path(home) / "bin") + os.pathsep + env.get("PATH", "")
    existing_pythonpath = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(REPO_ROOT) + (
        os.pathsep + existing_pythonpath if existing_pythonpath else ""
    )
    # Plugin files are editable at runtime; never reuse or leave stale bytecode for an edited file.
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONPYCACHEPREFIX"] = str(
        Path(home).resolve() / "runtime" / "plugin-pycache" / os.urandom(8).hex()
    )
    if agent:
        env["MULTI_FREEHAND_AGENT"] = agent
    if url:
        env["MULTI_FREEHAND_URL"] = url
    if turn is not None:
        env["MULTI_FREEHAND_TURN"] = str(turn)
    return env


def run_cli(
    home: Path,
    name: str,
    args: list[str],
    *,
    agent: str | None = None,
    url: str | None = None,
    turn: Any = None,
    stdin_text: str | None = None,
) -> str:
    plugin = plugin_registry.require_plugin(home, name)
    argv = _argv(plugin) + list(args)
    try:
        proc = subprocess.run(
            argv,
            cwd=str(plugin["path"]),
            env=_env(home, agent=agent, url=url, turn=turn),
            input=stdin_text,
            capture_output=True,
            text=True,
        )
    except OSError as exc:
        raise plugin_registry.PluginError(f"cannot run plugin {name}: {exc}") from None
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        suffix = f": {detail}" if detail else ""
        raise plugin_registry.PluginError(f"plugin {name} failed (exit {proc.returncode}){suffix}")
    return proc.stdout


def exec_cli(
    home: Path,
    name: str,
    args: list[str],
    *,
    agent: str | None = None,
    url: str | None = None,
) -> int:
    plugin = plugin_registry.require_plugin(home, name)
    argv = _argv(plugin) + list(args)
    try:
        proc = subprocess.run(
            argv,
            cwd=str(plugin["path"]),
            env=_env(home, agent=agent, url=url),
        )
    except OSError as exc:
        raise plugin_registry.PluginError(f"cannot run plugin {name}: {exc}") from None
    return proc.returncode


def _plugin_output(
    home: Path,
    plugin: dict[str, Any],
    command: list[str],
    *,
    agent: str,
    input_text: str,
    turn: Any = None,
) -> str:
    try:
        proc = subprocess.run(
            _resolve_argv(command),
            cwd=str(plugin["path"]),
            env=_env(home, agent=agent, url=os.environ.get("MULTI_FREEHAND_URL"), turn=turn),
            input=input_text,
            capture_output=True,
            text=True,
        )
    except OSError:
        return ""
    if proc.returncode != 0:
        return ""
    return proc.stdout.strip()


def _prompt_plugins(home: Path) -> list[dict[str, Any]]:
    ordered = sorted(
        plugin_registry.list_plugins(home),
        key=lambda plugin: (0 if plugin["kind"] == "external" else 1, plugin["id"]),
    )
    return [
        plugin
        for plugin in ordered
        if plugin.get("enabled", True) and plugin["kind"] in ("external", "internal")
    ]


PLUGINS_NOTE = "Plugins can be modified at runtime; changes take effect without restarting."


def _channel_binding_text(channel: str, account: str) -> str:
    address = f"channel:{channel}:{account}"
    return (
        f"You are Chat bound to channel `{channel}`, account `{account}` (channel address `{address}`). "
        "For ordinary messages, prefer sending them to the channel through the `message` tool, "
        "which uses `send` to deliver the contents of `message`. "
        "To reply to an inbound channel message, set the `message` tool's `target` to that message's `source` "
        "address (including its `:<peer>` suffix); the bare channel address has no peer and cannot route a reply."
    )


def _plugin_entry(plugin: dict[str, Any], body: str, *, body_gap: str = "\n\n") -> str:
    description = str(plugin.get("description") or "").strip()
    path = str(plugin.get("path") or "")
    lines = [f"### {plugin['id']}"]
    if description:
        lines.append(description)
    if path:
        lines.append(f"Path: {path}")
    text = "\n".join(lines)
    return f"{text}{body_gap}{body}" if body else text


def _plugin_system_body(home: Path, plugin: dict[str, Any], record: dict[str, Any] | None = None) -> str:
    system = plugin.get("system")
    if not system:
        return ""
    agent = {**record, "address": f"agent:{record.get('id')}"} if record is not None else None
    return _plugin_output(
        home,
        plugin,
        system,
        agent=agent["address"] if agent else "",
        input_text=json.dumps({"agent": agent}, ensure_ascii=False),
    ).strip()


def system_contributions(home: Path) -> list[str]:
    """Shared internal plugin entries for the global system prompt (identical for every agent)."""
    contributions: list[str] = []
    for plugin in _prompt_plugins(home):
        if plugin["kind"] != "internal":
            continue
        cli_line = f"CLI: `multi-freehand plugin {plugin['id']} --help`"
        contributions.append(_plugin_entry(plugin, cli_line, body_gap="\n"))
    return contributions


def plugins_prompt(home: Path) -> str:
    entries = system_contributions(home)
    if not entries:
        return ""
    return "## Plugins\n\n" + PLUGINS_NOTE + "\n\n" + "\n\n".join(entries)


def channel_binding_prompt(home: Path, record: dict[str, Any]) -> str:
    """Per-Chat channel binding and matching channel-plugin prompt for the dynamic turn prefix."""
    if record.get("kind") != "chat":
        return ""
    channel = str(record.get("channel") or "")
    account = str(record.get("account") or "")
    plugin = plugin_registry.channel_plugin(home, channel)
    parts: list[str] = []
    if plugin is None and channel != "local":
        parts.append(
            f"No channel plugin is registered for `{channel}`. "
            "Run `multi-freehand plugins` to see registered plugins."
        )
    parts.append(_channel_binding_text(channel, account))
    if channel == "local":
        parts.append("Local is built into the runtime. Send replies with the `message` tool "
                     "using a message map with `text` and the inbound `conversation_id` when present.")
    if plugin is not None:
        parts.append(_plugin_entry(plugin, _plugin_system_body(home, plugin, record), body_gap="\n"))
    return "## Your channel\n\n" + "\n\n".join(parts)
