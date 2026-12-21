"""Forward instance requests through the locally authenticated ABox CLI."""
import json
import hashlib
import http.client
import re
import secrets
import select
import shlex
import shutil
import subprocess
import threading
import time
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit
from urllib.request import getproxies, proxy_bypass
from multi_freehand.runtime.platform_compat import command_argv


class BridgeUnavailable(RuntimeError):
    pass


IDLE_CONNECTION_TTL = 30.0


class Session:
    def __init__(self, cli, box, repo, root, port, gateway, token_file):
        self.token_file = token_file
        self.gateway = gateway
        self.key = secrets.token_hex(32)
        self.idle = []
        self.lock = threading.Lock()
        self.closed = False
        self.used = time.monotonic()
        session_id = "".join(secrets.choice("abcdefghijklmnopqrstuvwxyz0123456789") for _ in range(6))
        # wsh 的会话命令可能可见，只把随机密钥的摘要放进命令。
        command = shlex.join(["env", "PYTHONPATH=" + repo, "python3", "plugins/backend/abox/bridge.py",
                              "--serve", root, str(port), hashlib.sha256(self.key.encode()).hexdigest()])
        result = subprocess.run(command_argv([cli, "exec", "-b", box, "--", "wsh", "new", "--type", "web",
                                 "--cwd", repo, "--id-only", "--session", session_id,
                                 "--title", "Multi-FreeHand bridge " + session_id, "-c", command]),
                                capture_output=True, text=True, encoding="utf-8", timeout=30, check=True)
        sid = result.stdout.strip()
        if sid != session_id:
            raise BridgeUnavailable("Invalid ABox bridge session")
        self.prefix = gateway.path.removesuffix("/probe/ready") + "/" + sid
        self.call("/ready", {}, 20)

    def close(self):
        with self.lock:
            self.closed = True
            for _, conn in self.idle:
                conn.close()
            self.idle.clear()

    @staticmethod
    def _usable_idle_connection(conn, since, now):
        if now - since > IDLE_CONNECTION_TTL or getattr(conn, "close_connection", False):
            return False
        sock = getattr(conn, "sock", None)
        if sock is None:
            return False
        try:
            if hasattr(sock, "pending") and sock.pending():
                return False
            # An idle keep-alive socket must have nothing to read and no error.
            # Readability means EOF from the gateway or unexpected protocol data.
            readable, _, errored = select.select([sock], [], [sock], 0)
            return not readable and not errored
        except (OSError, ValueError):
            return False

    def _take_connection(self, timeout):
        while True:
            with self.lock:
                if not self.idle:
                    return http.client.HTTPSConnection(
                        self.gateway.hostname, self.gateway.port, timeout=timeout)
                since, conn = self.idle.pop()
            if self._usable_idle_connection(conn, since, time.monotonic()):
                return conn
            conn.close()

    def call(self, endpoint, payload, timeout, *, allow_redirect=True):
        conn = self._take_connection(timeout)
        try:
            conn.timeout = timeout
            if conn.sock:
                conn.sock.settimeout(timeout)
            conn.request("POST", self.prefix + endpoint, json.dumps({**payload, "sessionKey": self.key}).encode(), {
                "Authorization": "Bearer " + self.token_file.read_text().strip(),
                "Content-Type": "application/json",
            })
            response = conn.getresponse()
            if allow_redirect and endpoint == "/ready" and response.status in (307, 308):
                # 网关可能将 /box/ 规范化为 /namespace_box/；只在握手时接受同会话的相对路径。
                location = response.getheader("Location", "")
                suffix = self.prefix[self.prefix.rindex("/_p/"):] + "/ready"
                if re.fullmatch(r"/[a-zA-Z0-9_.-]+" + re.escape(suffix), location):
                    self.prefix = location.removesuffix("/ready")
                    conn.close()
                    return self.call("/ready", payload, timeout, allow_redirect=False)
            if response.getheader("X-MFH-Bridge-Version") != "1" or response.status in (403, 503):
                raise BridgeUnavailable(f"ABox bridge unavailable (HTTP {response.status})")
            result = json.loads(response.read())
            if response.status != 200:
                raise ValueError(result.get("error", "ABox instance request failed"))
            with self.lock:
                if (not self.closed and conn.sock and not getattr(conn, "close_connection", False)
                        and len(self.idle) < 4):
                    self.idle.append((time.monotonic(), conn))
                    conn = None
            return result
        except (OSError, http.client.HTTPException, json.JSONDecodeError) as exc:
            raise BridgeUnavailable("ABox bridge connection interrupted") from exc
        finally:
            if conn is not None:
                conn.close()


_lock = threading.Lock()
_current = _target = None


def session_for(cli, box, repo, root, port):
    global _current, _target
    target = cli, box, repo, root, port
    with _lock:
        if _current and target == _target and time.monotonic() - _current.used < 150:
            _current.used = time.monotonic()
            return _current
        if _current:
            _current.close()
            _current = None
        token_file = Path.home() / ".abox" / "tokens" / box
        if "/" not in box or not token_file.is_file():
            return None
        # 网关由已登录的 CLI 选择；凭证不发往其他主机。
        route = "/_p/probe/ready"
        cmd = subprocess.run(command_argv([cli, "-b", box, "api", "GET", route, "--dry-run"]),
                             capture_output=True, text=True, encoding="utf-8", timeout=10, check=True)
        urls = re.findall(r"^GET (https://\S+)$", cmd.stdout, re.M)
        if len(urls) != 1:
            return None
        gateway = urlsplit(urls[0])
        if (not gateway.hostname or gateway.username or gateway.query or gateway.fragment
                or not gateway.path.endswith(route)
                or ((getproxies().get("https") or getproxies().get("all")) and not proxy_bypass(gateway.hostname))):
            return None
        _current = Session(*target, gateway, token_file)
        _target = target
        return _current


def request(config, method, path, body):
    global _current
    box = config.get("box", "")
    root = config.get("instanceRoot", "")
    repo = config.get("repoPath", "/root/Desktop/xiaoyu/Multi-FreeHand")
    port = config.get("runtimePort", 4318)
    name = r"[A-Za-z0-9_][A-Za-z0-9_.-]*"
    if not isinstance(box, str) or not re.fullmatch(f"{name}(/{name})?", box):
        raise ValueError("Configure the target Box in Plugins → ABox.")
    for value in (root, repo):
        if not isinstance(value, str) or not value.startswith("/") or ".." in PurePosixPath(value).parts:
            raise ValueError("Configure absolute instance and repository directories in Plugins → ABox.")
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("runtimePort must be an integer between 1 and 65535")
    cli = shutil.which("abox-cli") or str(Path.home() / ".local/bin/abox-cli")
    timeout = 1830 if urlsplit(path).path == "/api/instance/start" else 90
    for attempt in range(2):
        session = session_for(cli, box, repo, root, port)
        if session is None:
            break
        try:
            return session.call("/rpc", dict(method=method, path=path, body=body), timeout)
        except BridgeUnavailable as exc:
            with _lock:
                if _current is session:
                    session.close()
                    _current = None
            if method != "GET":
                raise RuntimeError("Connection lost; request outcome unknown. Check state before retrying.") from exc
            if attempt:
                raise
    # 未配置可复用的 HTTPS 登录态时沿用 CLI 的连接方式。
    args = [cli, "exec", "-b", box, "--cwd", repo, "--",
            "python3", "plugins/backend/abox/bridge.py"]
    payload = dict(root=str(PurePosixPath(root)), port=port, method=method, path=path, body=body)
    proc = subprocess.run(command_argv(args), input=json.dumps(payload) + "\n",
                          capture_output=True, text=True, encoding="utf-8", timeout=timeout)
    if proc.returncode:
        raise RuntimeError(proc.stderr.strip()[-800:] or proc.stdout.strip()[-400:] or "ABox request failed")
    return json.loads(proc.stdout)
