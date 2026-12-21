"""核心服务入口：runtime 拥有 Router 和渠道进程，Web 通过控制接口访问它。"""

from __future__ import annotations

from . import platform_compat as fcntl
import json
import os
import signal
import threading
from contextlib import ExitStack, contextmanager
from pathlib import Path

from . import credentials, viewer, plugin_registry, plugin_prefix, plugins
from .channel_workers import ChannelWorkerSupervisor
from .control import control_server
from .instance import RuntimeController
from .router import Router


@contextmanager
def shutdown_event():
    stopped = threading.Event()
    with ExitStack() as stack:
        for sig in (signal.SIGTERM, signal.SIGINT):
            previous = signal.signal(sig, lambda *_: stopped.set())
            stack.callback(signal.signal, sig, previous)
        yield stopped


def run_runtime(home: Path, host: str, port: int, *, watch_web: bool = False) -> None:
    fcntl.own_process_tree()
    home = home.resolve()
    home.mkdir(parents=True, exist_ok=True)
    with ExitStack() as stack:
        lock = stack.enter_context((home / ".runtime.lock").open("a"))
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError(f"runtime already owns {home}") from None
        stopped = stack.enter_context(shutdown_event())
        if watch_web:
            def watch_owner():
                # Web 独占管道的写端；即使被 SIGKILL，内核也会关闭写端。
                os.read(0, 1)
                stopped.set()
            threading.Thread(target=watch_owner, daemon=True).start()
        router = Router(home)
        server = stack.enter_context(control_server(router, host, port, "runtime", stop=stopped.set))
        url = f"http://{host}:{server.server_port}"
        os.environ["MULTI_FREEHAND_URL"] = router.url = url
        credentials.load_credentials(home)
        stack.callback(router.close)
        router.start()
        supervisor = ChannelWorkerSupervisor(home, url)
        stack.callback(supervisor.stop)
        supervisor.start()
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        stack.callback(server.shutdown)
        print(json.dumps({"runtime": url, "home": str(home)}), flush=True)
        stopped.wait()


def run_web(home: Path, port: int, runtime_port: int, *, management_only: bool = False) -> None:
    home = home.resolve()
    registered = plugin_registry.list_plugins(home)
    # Shared state must also be ready when the workbench opens with runtime stopped.
    for plugin in registered:
        if plugin["kind"] == "internal" and plugin["enabled"]:
            plugin_prefix.initialize(home, plugin, plugins.BUNDLED_PLUGINS_ROOT)
    controller = RuntimeController(home, runtime_port)
    with shutdown_event() as stopped:
        remote = not management_only and any(p['kind'] == 'backend' and p['enabled']
                                             for p in registered)
        state = "connecting" if remote else controller.status()
        with viewer.start_viewer(home, port, router=controller, instance=controller, management_only=management_only) as server:
            print(json.dumps({"web": f"http://127.0.0.1:{server.server_port}/", "runtime": controller.url, "instance": state}), flush=True)
            try:
                stopped.wait()
            finally:
                server.shutdown()
                controller.close()
