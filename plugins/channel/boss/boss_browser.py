"""独立账号 Chrome/CDP 客户端，仅使用标准库，不接管用户日常浏览器。

参考 dsh-boss-job 0.8.1 的登录 URL、站内列表接口和页面选择器；
身份校验、生命周期、消息游标和回执逻辑由本插件实现。
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from _shared import common as c
from _shared import platform_compat as fcntl
from _shared.ws import WebSocket

ORIGIN = "https://www.zhipin.com"
LOGIN_PATH = "/web/user/?ka=header-login"
CHAT_PATH = "/web/geek/chat"
LOGIN_TTL = 180
DOM = Path(__file__).with_name("boss_dom.js").read_text(encoding="utf-8")


def find_chrome(config: dict[str, Any]) -> str:
    requested = config.get("browserPath")
    candidates = [requested] if requested else [
        shutil.which("google-chrome"), shutil.which("chromium"), shutil.which("chromium-browser"),
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
        *[str(Path(os.environ[key]) / suffix)
          for key in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA")
          if os.environ.get(key)
          for suffix in ("Google/Chrome/Application/chrome.exe", "Microsoft/Edge/Application/msedge.exe")],
    ]
    for path in candidates:
        if isinstance(path, str) and os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    raise ValueError("未找到 Chrome/Chromium；请安装浏览器或设置账号 browserPath")


def _chrome_version(binary: str) -> str:
    try:
        output = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return "121.0.6167.85"
    match = re.search(r"\d+(?:\.\d+){3}", output)
    return match.group(0) if match else "121.0.6167.85"


def _browser_identity(version: str) -> tuple[str, str, dict[str, Any]]:
    """普通桌面 Chrome 的 UA / navigator.platform / Client Hints，避免 HeadlessChrome 与自动化标记。"""
    major = version.split(".", 1)[0]
    if sys.platform == "darwin":
        user_agent = (f"Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
                      f"Chrome/{major}.0.0.0 Safari/537.36")
        platform_name = "MacIntel"
        platform_value = "macOS"
        architecture = "arm" if platform.machine() == "arm64" else "x86"
        platform_version = ".".join((platform.mac_ver()[0] or "14.0").split(".")[:3]) or "14.0.0"
    elif os.name == "nt":
        user_agent = (f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                      f"Chrome/{major}.0.0.0 Safari/537.36")
        platform_name, platform_value, architecture, platform_version = "Win32", "Windows", "x86", "10.0.0"
    else:
        user_agent = (f"Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
                      f"Chrome/{major}.0.0.0 Safari/537.36")
        platform_name, platform_value, architecture = "Linux x86_64", "Linux", "x86"
        platform_version = platform.release().split("-", 1)[0] or "6.8.0"
    metadata = {
        "brands": [{"brand": "Google Chrome", "version": major}, {"brand": "Chromium", "version": major},
                   {"brand": "Not A(Brand", "version": "99"}],
        "fullVersionList": [{"brand": "Google Chrome", "version": version},
                            {"brand": "Chromium", "version": version},
                            {"brand": "Not A(Brand", "version": "99.0.0.0"}],
        "fullVersion": version, "platform": platform_value, "platformVersion": platform_version,
        "architecture": architecture, "model": "", "mobile": False, "bitness": "64", "wow64": False,
    }
    return user_agent, platform_name, metadata


def _local_json(port: int, path: str) -> Any:
    # CDP 只连接本机，不经过外部代理。
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(f"http://127.0.0.1:{port}{path}", timeout=1) as response:
        return json.load(response)


class Tab:
    def __init__(self, url: str, timeout: float):
        self.socket = WebSocket(url, timeout=timeout, read_timeout=timeout)
        self.timeout = timeout
        self.seq = 0

    def call(self, method: str, params: dict | None = None) -> dict:
        self.seq += 1
        self.socket.send_text(json.dumps({"id": self.seq, "method": method, "params": params or {}}))
        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            self.socket.settimeout(max(0.05, deadline - time.monotonic()))
            response = json.loads(self.socket.recv_text())
            if response.get("id") != self.seq:
                continue
            if "error" in response:
                raise RuntimeError(f"Browser command failed: {method}")
            return response.get("result") or {}
        raise TimeoutError(f"Browser command timed out: {method}")

    def evaluate(self, expression: str) -> Any:
        result = self.call("Runtime.evaluate", {
            "expression": expression, "returnByValue": True, "awaitPromise": True,
            "timeout": int(self.timeout * 1000),
        })
        if result.get("exceptionDetails"):
            detail = result["exceptionDetails"].get("exception", {}).get("description", "")
            raise RuntimeError("Boss page adapter: " + str(detail).split("\n")[0][:240])
        return result.get("result", {}).get("value")

    def dom(self, expression: str) -> Any:
        return self.evaluate("(() => {" + DOM + "\nreturn (" + expression + ");})()")

    def wait(self, expression: str) -> Any:
        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            result = self.evaluate(expression)
            if result:
                return result
            time.sleep(0.1)
        raise TimeoutError("Boss 页面加载超时；请检查登录或页面验证")

    def navigate(self, url: str) -> None:
        result = self.call("Page.navigate", {"url": url})
        if result.get("errorText"):
            raise RuntimeError("Boss 页面无法加载")
        origin = urllib.parse.urlsplit(url)
        # 避免旧页面 readyState 已 complete 时过早继续执行。
        expected = json.dumps(origin.scheme + "://" + origin.netloc + origin.path)
        login_target = origin.path.startswith("/web/user")
        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            href = str(self.evaluate("location.href") or "")
            if "/web/passport/zp/verify" in href:
                raise c.HttpError("Boss 要求完成安全验证；请在账号浏览器完成验证后重试", rejected=True)
            if not login_target and ("/web/user" in href or "/web/passport" in href):
                raise c.HttpError("Boss 登录态已失效，请重新扫码登录", rejected=True)
            if self.evaluate(f"location.href.startsWith({expected}) && document.readyState === 'complete'"):
                return
            time.sleep(0.1)
        raise TimeoutError("Boss 页面加载超时；请检查登录或页面验证")

    def close(self) -> None:
        self.socket.close()


class BossClient:
    def __init__(self, pdir: Path, account: str, config: dict[str, Any]):
        if not c.ACCOUNT_RE.fullmatch(account):
            raise ValueError("Invalid account identifier")
        self.pdir, self.account, self.config = pdir, account, config
        self.directory = c.installed_dir(pdir) / "state" / "browser" / account
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.directory.chmod(0o700)
        self.profile = self.directory / "profile"
        self.login_file = self.directory / "login.json"
        self._user_agent = ""
        self._platform_name = ""
        self._user_agent_metadata: dict[str, Any] = {}
        timeout = config.get("timeoutMs", 12000)
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 500 <= timeout <= 30000:
            raise ValueError("timeoutMs must be between 500 and 30000")
        self.timeout = timeout / 1000

    def _runtime(self) -> tuple[int, str] | None:
        try:
            lines = (self.profile / "DevToolsActivePort").read_text().splitlines()
            port = int(lines[0])
            version = _local_json(port, "/json/version")
            url = version["webSocketDebuggerUrl"]
            if urllib.parse.urlsplit(url).path != lines[1]:
                return None
            return port, url
        except (OSError, ValueError, KeyError, IndexError):
            return None

    def _agent(self) -> tuple[str, str, dict[str, Any]]:
        if not self._user_agent:
            self._user_agent, self._platform_name, self._user_agent_metadata = _browser_identity(
                _chrome_version(find_chrome(self.config)))
        return self._user_agent, self._platform_name, self._user_agent_metadata

    def _emulate(self, tab: Tab) -> None:
        user_agent, platform_name, metadata = self._agent()
        tab.call("Emulation.setUserAgentOverride", {
            "userAgent": user_agent, "acceptLanguage": "zh-CN,zh", "platform": platform_name,
            "userAgentMetadata": metadata,
        })

    def _launch(self) -> tuple[int, str]:
        existing = self._runtime()
        if existing:
            return existing
        self.profile.mkdir(parents=True, exist_ok=True, mode=0o700)
        # 普通桌面 Chrome 指纹；HeadlessChrome UA 与 navigator.webdriver 会触发 Boss 风控（code 36）。
        command = [find_chrome(self.config), "--remote-debugging-address=127.0.0.1",
                   "--remote-debugging-port=0", f"--user-data-dir={self.profile}",
                   "--no-first-run", "--no-default-browser-check", "--disable-background-networking",
                   "--disable-sync", "--disable-extensions", "--window-size=1200,900",
                   "--disable-blink-features=AutomationControlled", "--lang=zh-CN", "--accept-lang=zh-CN,zh",
                   f"--user-agent={self._agent()[0]}"]
        if self.config.get("headless", True):
            command.append("--headless=new")
        command.append("about:blank")
        child = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, **fcntl.process_options())
        self._child = child
        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            runtime = self._runtime()
            if runtime:
                # 持久浏览器跨一次性 CLI 调用复用，不绑定 Worker 生命周期。
                threading.Thread(target=child.wait, daemon=True).start()
                return runtime
            if child.poll() is not None:
                raise RuntimeError("独立 Chrome 启动失败；检查 browserPath、显示环境与 profile 占用")
            time.sleep(0.1)
        child.terminate()
        child.wait(timeout=3)
        raise TimeoutError("独立 Chrome 启动超时")

    @contextmanager
    def _lock(self):
        with (self.directory / ".browser.lock").open("a+") as handle:
            deadline = time.monotonic() + self.timeout
            while True:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("Boss 账号浏览器正忙")
                    time.sleep(0.05)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    @contextmanager
    def session(self, *, login: bool = False):
        with self._lock():
            pending = c.read_json(self.login_file, {})
            if not login and pending.get("expires", 0) > time.time() and not pending.get("done"):
                raise ValueError("扫码登录进行中，请完成登录后再读取/发送")
            port, _ = self._launch()
            pages = [p for p in _local_json(port, "/json/list") if p.get("type") == "page"]
            if len(pages) != 1:
                raise ValueError("独立浏览器页面数量异常；请 browser-close 后重试")
            tab = Tab(pages[0]["webSocketDebuggerUrl"], self.timeout)
            try:
                self._emulate(tab)
                yield tab
            finally:
                tab.close()

    def _cookie(self, tab: Tab) -> str:
        cookies = tab.call("Network.getCookies", {"urls": [ORIGIN]})["cookies"]
        return next((x["value"] for x in cookies if x["name"] == "wt2" and x.get("value")), "")

    def _guard(self, tab: Tab) -> None:
        if "/web/passport/zp/verify" in str(tab.evaluate("location.href") or ""):
            raise c.HttpError("Boss 要求完成安全验证；请在账号浏览器完成验证后重试", rejected=True)
        if not self._cookie(tab):
            raise c.HttpError("Boss 登录态已失效，请重新扫码登录", rejected=True)
        problem = tab.evaluate("""(() => {
          const visible = el => el && el.getBoundingClientRect().width > 0;
          if (visible(document.querySelector('.header-login-btn'))) return '登录态已失效';
          if ([...document.querySelectorAll('.geetest_panel, .verify-wrap, iframe[src*="captcha"]')].some(visible))
            return '平台要求人工验证，请在本账号浏览器完成验证';
          let text = document.body ? document.body.innerText : '';
          for (const selector of ['.chat-conversation', '.user-list']) {
            const part = document.querySelector(selector);
            if (part && part.innerText) text = text.replace(part.innerText, '');
          }
          if (/安全验证|请完成验证|验证身份|滑块验证|账号异常|操作过于频繁|行为异常|今日沟通.{0,8}上限|已达今日上限|沟通过多|次数已用完/.test(text))
            return '平台要求人工验证或触发频率限制，请暂停自动操作并完成验证';
          return '';
        })()""")
        if problem:
            raise c.HttpError(problem, rejected=True)

    def _chat(self, tab: Tab) -> None:
        expected = ORIGIN + CHAT_PATH
        if not str(tab.evaluate("location.href") or "").startswith(expected):
            tab.navigate(expected)
        self._guard(tab)

    def _inbox(self, tab: Tab, page: int) -> dict:
        self._chat(tab)
        result = tab.evaluate("""(async () => {
          const controller = new AbortController();
          const timer = setTimeout(() => controller.abort(), %d);
          try {
            const response = await fetch('/wapi/zprelation/friend/getGeekFriendList.json', {
              method:'POST', credentials:'include', signal:controller.signal,
              headers:{'x-requested-with':'XMLHttpRequest','content-type':'application/x-www-form-urlencoded;charset=UTF-8'},
              body:'page=%d'});
            if (!response.ok) throw Error('Inbox request failed');
            return await response.json();
          } finally {clearTimeout(timer);}
        })()""" % (int(self.timeout * 800), page))
        if not isinstance(result, dict) or result.get("code") != 0:
            detail, hint = "", "请检查登录/平台验证"
            if isinstance(result, dict) and result.get("code") is not None:
                code = result.get("code")
                message = str(result.get("message") or result.get("msg") or "").strip()[:120]
                detail = f"（code={code}" + (f"：{message}" if message else "") + "）"
                if code == 36:
                    hint = "请在账号浏览器完成 Boss 安全验证后重试"
            raise c.HttpError("Boss 拒绝会话列表请求" + detail + "；" + hint, rejected=True)
        data = result.get("zpData") or {}
        rows = data.get("result")
        if not isinstance(rows, list):
            raise ValueError("Boss inbox response format changed")
        items = []
        pairs = set()
        for raw in rows:
            if not isinstance(raw, dict):
                raise ValueError("Boss inbox item format changed")
            boss, job = raw.get("encryptBossId") or raw.get("bossId"), raw.get("encryptJobId") or raw.get("jobId")
            if not isinstance(boss, str) or not boss or not isinstance(job, str) or not job or (boss, job) in pairs:
                raise ValueError("Boss inbox stable identity missing or ambiguous")
            pairs.add((boss, job))
            unread = raw.get("unreadMsgCount", raw.get("unreadCount", 0))
            try:
                unread = max(0, int(unread))
            except (TypeError, ValueError, OverflowError):
                unread = 0
            last_ts = raw.get("lastTS")
            items.append({"bossId": boss, "jobId": job, "bossName": raw.get("name") or raw.get("bossName") or "",
                          "bossTitle": raw.get("title") or "", "company": raw.get("brandName") or "",
                          "lastMsg": raw.get("lastMsg") or raw.get("lastText") or "",
                          "lastTime": raw.get("lastTime") or "",
                          "lastMsgId": str(raw.get("lastMsgId")) if raw.get("lastMsgId") is not None else "",
                          "lastTS": last_ts if isinstance(last_ts, (int, float)) and not isinstance(last_ts, bool) else 0,
                          "unreadCount": unread})
        has_more = data.get("hasMore", data.get("hasNext"))
        return {"items": items, "hasMore": bool(rows) if has_more is None else bool(has_more), "page": page}

    def inbox(self, page: int = 1) -> dict:
        with self.session() as tab:
            return self._inbox(tab, page)

    def _thread(self, tab: Tab, boss: str, job: str) -> dict:
        self._chat(tab)
        args = json.dumps(boss) + "," + json.dumps(job)
        previous = tab.dom(f"""(() => {{
          const root=document.querySelector('.chat-conversation');
          return {{same:matches(root,{args}),ids:root?rows(root).map(m=>m.id):[]}};
        }})()""")
        if not previous["same"]:
            try:
                tab.wait("(() => {" + DOM + f"""
                  const matchesNow=[...document.querySelectorAll('.user-list .friend-content')]
                    .filter(el=>matches(el,{args}));
                  if(matchesNow.length>1) throw Error('会话 identity ambiguous');
                  return matchesNow.length===1;
                """ + "})()")
            except TimeoutError:
                raise ValueError("未找到稳定会话 identity；请检查页面是否已加载目标会话") from None
            tab.dom(f"openThread({args})")
            # 当前身份可能先于异步消息列表更新；旧消息仍在时不能读取或发送。
            tab.wait("(() => {" + DOM + f"""
              try {{
                const root=conversation({args});
                const old=new Set({json.dumps(previous["ids"])});
                return !root.querySelector('.loading, .is-loading') && !rows(root).some(m=>old.has(m.id));
              }} catch (_) {{return false;}}
            """ + "})()")
        self._guard(tab)
        return tab.dom(f"readThread({args})")

    def thread(self, boss: str, job: str) -> dict:
        with self.session() as tab:
            return self._thread(tab, boss, job)

    def send(self, boss: str, job: str, text: str) -> dict:
        with self.session() as tab:
            try:
                before = self._thread(tab, boss, job)
            except Exception as exc:
                raise c.HttpError(str(exc), rejected=True) from None
            ids = {row["id"] for row in before["messages"]}
            args = ",".join(json.dumps(x) for x in (boss, job, text))
            # 点击与回执检查之间任何异常均为 unknown，绝不再次点击。
            try:
                tab.dom(f"sendText({args})")
                deadline = time.monotonic() + self.timeout
                while time.monotonic() < deadline:
                    self._guard(tab)
                    thread = tab.dom(f"readThread({json.dumps(boss)},{json.dumps(job)})")
                    candidates = [row for row in thread["messages"]
                                  if row["id"] not in ids and row["sender"] == "me" and row["text"] == text]
                    if len(candidates) == 1 and candidates[0].get("confirmed") and not candidates[0].get("failed"):
                        return {"messageId": candidates[0]["id"]}
                    time.sleep(0.1)
            except Exception as exc:
                raise c.HttpError("发送结果不明确：" + str(exc), rejected=False) from None
            return {"clicked": True, "reason": "页面未提供明确的平台发送成功回执；请人工核对"}

    def _profile(self, tab: Tab) -> dict:
        self._inbox(tab, 1)
        name = tab.evaluate("""(document.querySelector('.user-name, .nav-figure-name, .nav-figure .label-text')?.innerText || '').trim()""")
        return {"ok": True, "name": str(name or self.account)}

    def verify(self) -> dict:
        with self.session() as tab:
            result = self._profile(tab)
            c.write_channel_credential(self.pdir, self.account, {"provider": "browser-cdp-v1", "name": result["name"]})
            return result

    def login_start(self) -> dict:
        with self.session(login=True) as tab:
            initial = self._cookie(tab)
            key = uuid.uuid4().hex
            pending = {"key": key, "expires": time.time() + LOGIN_TTL,
                       "initial": hashlib.sha256(initial.encode()).hexdigest()}
            c.write_json(self.login_file, pending)
            self.login_file.chmod(0o600)
            try:
                if initial:
                    tab.call("Network.deleteCookies", {"name": "wt2", "url": ORIGIN})
                tab.navigate(ORIGIN + LOGIN_PATH)
                box = tab.wait("""(() => {
                  const el = [...document.querySelectorAll('.qr-code-box img, .qr-code-box canvas, .qr-img-box img, .qr-img-box canvas, .qrcode-box img, .qrcode-box canvas, .qrcode img, .qrcode canvas, .qr-code img, .qr-code canvas, .login-qrcode img, .login-qrcode canvas, .scan-code img')]
                    .find(x => x.getBoundingClientRect().width > 60 && (!('complete' in x) || x.complete && x.naturalWidth));
                  if (el) {
                    const r=el.getBoundingClientRect(); return {x:r.x,y:r.y,width:r.width,height:r.height,scale:1};
                  }
                  const sw = [...document.querySelectorAll('a, button, .login-switch, .switch-login, .switch-tip')]
                    .find(x => x.innerText.trim().includes('扫码登录') && x.getBoundingClientRect().width > 0);
                  if (sw) sw.click();
                  return null;
                })()""")
                image = tab.call("Page.captureScreenshot", {"format": "png", "clip": box})["data"]
                return {"key": key, "image": "data:image/png;base64," + image}
            except Exception:
                self.login_file.unlink(missing_ok=True)
                raise

    def login_poll(self, key: Any) -> dict:
        with self.session(login=True) as tab:
            pending = c.read_json(self.login_file, {})
            if not isinstance(key, str) or pending.get("key") != key or pending.get("expires", 0) < time.time():
                return {"status": "expired"}
            token = self._cookie(tab)
            if token and hashlib.sha256(token.encode()).hexdigest() != pending.get("initial"):
                result = self._profile(tab)
                c.write_channel_credential(self.pdir, self.account, {"provider": "browser-cdp-v1", "name": result["name"]})
                c.write_json(self.login_file, {**pending, "done": True})
                self.login_file.chmod(0o600)
                return {"status": "done", "name": result["name"]}
            status = tab.evaluate("""(() => {
              const text = [...document.querySelectorAll('.qr-code-box, .qr-img-box, .scan-app-wrapper, .qrcode-box, .qr-code, .login-qrcode, .qrcode')]
                .map(x => x.innerText || '').join(' ');
              if (/已失效|已过期/.test(text)) return 'expired';
              if (/扫描成功|扫码成功|手机.*确认/.test(text)) return 'scanned';
              return 'pending';
            })()""")
            if status == "expired":
                self.login_file.unlink(missing_ok=True)
            return {"status": status}

    def _verification_state(self, tab: Tab) -> dict[str, Any]:
        info = tab.evaluate("""(() => ({
          url: String(location.href || ''),
          title: String(document.title || ''),
          text: String(document.body ? document.body.innerText : '').slice(0, 2000)
        }))()""") or {}
        url = str(info.get("url") or "")
        return {
            "url": url,
            "title": str(info.get("title") or ""),
            "text": str(info.get("text") or ""),
            "verification": "/web/passport/zp/verify" in url,
        }

    def verification_shot(self) -> dict:
        """打开账号浏览器当前页面并返回截图，用于在 headless 环境完成人工验证。"""
        with self.session(login=True) as tab:
            try:
                tab.navigate(ORIGIN + CHAT_PATH)
            except (c.HttpError, TimeoutError, RuntimeError):
                pass
            deadline = time.monotonic() + min(self.timeout, 3.0)
            while time.monotonic() < deadline:
                if tab.evaluate("document.readyState === 'complete'"):
                    break
                time.sleep(0.1)
            state = self._verification_state(tab)
            image = tab.call("Page.captureScreenshot", {"format": "png"})["data"]
            return {**state, "image": "data:image/png;base64," + image}

    def verification_click(self, x: Any, y: Any) -> dict:
        """把坐标点击转发到账号浏览器，并返回点击后的页面截图。"""
        if isinstance(x, bool) or isinstance(y, bool) or not isinstance(x, (int, float)) or not isinstance(y, (int, float)):
            raise ValueError("x and y must be numbers")
        if not math.isfinite(float(x)) or not math.isfinite(float(y)):
            raise ValueError("x and y must be finite")
        if not 0 <= float(x) <= 10000 or not 0 <= float(y) <= 10000:
            raise ValueError("x and y must be within 0..10000")
        with self.session(login=True) as tab:
            tab.call("Input.dispatchMouseEvent", {"type": "mousePressed", "x": float(x), "y": float(y),
                                                   "button": "left", "clickCount": 1})
            tab.call("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": float(x), "y": float(y),
                                                   "button": "left", "clickCount": 1})
            time.sleep(0.5)
            state = self._verification_state(tab)
            image = tab.call("Page.captureScreenshot", {"format": "png"})["data"]
            return {"clicked": {"x": float(x), "y": float(y)}, **state,
                    "image": "data:image/png;base64," + image}

    def close(self) -> dict:
        with self._lock():
            runtime = self._runtime()
            if runtime:
                tab = Tab(runtime[1], self.timeout)
                try:
                    tab.call("Browser.close")
                except (OSError, ConnectionError):
                    pass
                finally:
                    tab.close()
                # Browser.close 的协议响应可能早于 profile 写盘完成。
                deadline = time.monotonic() + self.timeout
                while self._runtime() and time.monotonic() < deadline:
                    time.sleep(0.05)
                child = getattr(self, "_child", None)
                if child is not None:
                    child.wait(timeout=self.timeout)
                elif (self.profile / "SingletonLock").exists():
                    while (self.profile / "SingletonLock").exists() and time.monotonic() < deadline:
                        time.sleep(0.05)
            self.login_file.unlink(missing_ok=True)
        return {"closed": True, "profileRetained": True}
