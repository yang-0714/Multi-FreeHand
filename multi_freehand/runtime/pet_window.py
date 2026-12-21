"""为本机工作台打开可选的 Electron 桌宠窗口。"""
import ipaddress
import os
from pathlib import Path
import shutil
import subprocess
import threading
from urllib.parse import urlencode
from . import platform_compat

_install_lock = threading.Lock()


def executable(home):
    private = home / ("runtime/pet-desktop/node_modules/electron/dist/electron.exe" if os.name == "nt"
                      else "runtime/pet-desktop/node_modules/.bin/electron")
    return shutil.which(os.environ.get("MULTI_FREEHAND_ELECTRON") or str(private)) or shutil.which("electron")


def launch(home, handler, account, conversation, draft):
    port = handler.server.server_port
    hosts = [f"{host}:{port}" for host in ("localhost", "127.0.0.1", "[::1]")]
    host = handler.headers.get("Host")
    if (not ipaddress.ip_address(handler.client_address[0]).is_loopback or host not in hosts
            or handler.headers.get("Origin") != f"http://{host}"):
        raise ValueError("The desktop window can only be opened from the local workbench.")
    command = executable(home)
    if not command:
        with _install_lock:
            command = executable(home)
            if not command:
                npm = shutil.which("npm")
                if not npm:
                    raise ValueError("Install npm to use the desktop pet, or choose the browser pet.")
                desktop = home / "runtime/pet-desktop"
                result = subprocess.run(platform_compat.command_argv(
                    [npm, "install", "--prefix", str(desktop), "--cache", str(desktop / "npm-cache"),
                     "electron@39.8.10"]), capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300)
                command = executable(home)
                if result.returncode or not command:
                    raise ValueError("Electron installation failed: " + result.stderr.strip()[-300:])
    params = {"account": account}
    if conversation:
        params["conversation"] = conversation
    if draft:
        params["draft"] = "1"
    url = f"http://{host}/pet?{urlencode(params)}"
    script = Path(__file__).resolve().parents[1] / "web" / "pet-desktop.cjs"
    subprocess.Popen(platform_compat.command_argv([command, str(script), url]),
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, **platform_compat.process_options())
    return {"opened": True}
