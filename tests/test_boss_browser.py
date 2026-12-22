"""在独立 Chrome 和本地 HTTP 页面验证 CDP 适配，不联系 Boss、不发真实消息。"""
import importlib.util
import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from tests.test_boss_job import boss


FIXTURE = """
<!doctype html><meta charset="utf-8">
<div class="user-name">测试账号</div>
<div class="login-view"></div>
<div class="scan-app-wrapper">
<div class="qr-code-box" style="display:none"><div class="qr-img-box"><canvas width="180" height="180"></canvas></div>
<div class="qr-tip"></div></div>
</div>
<div class="user-list">
<div class="friend-content" data-boss-id="b1" data-job-id="j1">同名HR</div>
<div class="friend-content" data-boss-id="b2" data-job-id="j2">同名HR</div>
</div>
<div class="chat-conversation"><ul></ul><textarea id="chat-input"></textarea>
<button class="btn-send">发送</button></div>
<script>
setTimeout(()=>{
 const sw=document.createElement('div');
 sw.className='switch-tip';sw.textContent='APP扫码登录';
 sw.onclick=()=>{
  document.querySelector('.qr-code-box').style.display='block';
  sw.style.display='none';
 };
 document.querySelector('.login-view').append(sw);
},150);
const root=document.querySelector('.chat-conversation');
window.sent=[];
window.rows=[
 {id:'m1',sender:'hr',text:'你好',time:'1'},
 {id:'m2',sender:'me',text:'旧回复',time:'2'}
];
function render(){
 root.querySelector('ul').innerHTML=rows.map(m=>
 `<li class="message-item item-${m.sender==='me'?'myself':'friend'}"
 data-message-id="${m.id}" data-status="${m.status||''}"><span class="text">${m.text}</span>
 <span class="time">${m.time}</span></li>`).join('');
}
document.querySelectorAll('.friend-content').forEach(el=>el.onclick=()=>{
 document.querySelectorAll('.friend-content').forEach(e=>e.classList.remove('active'));
 el.classList.add('active');
 root.dataset.bossId=el.dataset.bossId;root.dataset.jobId=el.dataset.jobId;render();
});
document.querySelector('.btn-send').onclick=()=>{
 let text=document.querySelector('textarea').value;
 sent.push({boss:root.dataset.bossId,job:root.dataset.jobId,text});
 rows.push({id:'server-'+sent.length,sender:'me',text,time:'3',status:window.noAck?'sending':'sent'});
 render();document.querySelector('textarea').value='';
};
</script>
"""


class Handler(BaseHTTPRequestHandler):
    redirect_login = False

    def log_message(self, *_):
        pass

    def do_GET(self):
        if self.redirect_login and self.path.startswith("/web/geek/chat"):
            self.send_response(302)
            self.send_header("Location", "/web/user/?ka=header-login")
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html;charset=utf-8")
        self.end_headers()
        self.wfile.write(FIXTURE.encode())

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", "0")))
        items = [{"encryptBossId": "b1", "encryptJobId": "j1", "name": "同名HR", "unreadMsgCount": 1},
                 {"encryptBossId": "b2", "encryptJobId": "j2", "name": "同名HR", "unreadMsgCount": 0}]
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps({"code": 0, "zpData": {"result": items, "hasMore": False}}).encode())


class BossBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        path = boss.PDIR / "boss_browser.py"
        spec = importlib.util.spec_from_file_location("boss_browser", path)
        cls.browser = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.browser)
        try:
            cls.chrome = cls.browser.find_chrome({})
        except ValueError as exc:
            raise unittest.SkipTest(str(exc))
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.origin = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, {"MULTI_FREEHAND_HOME": self.tmp.name})
        self.env.start()
        self.origin_patch = patch.object(self.browser, "ORIGIN", self.origin)
        self.origin_patch.start()
        Handler.redirect_login = False
        self.client = self.browser.BossClient(boss.PDIR, "a", {"browserPath": self.chrome, "headless": True, "timeoutMs": 1500})

    def tearDown(self):
        Handler.redirect_login = False
        self.client.close()
        self.origin_patch.stop()
        self.env.stop()
        self.tmp.cleanup()

    def login(self):
        result = self.client.login_start()
        with self.client.session(login=True) as tab:
            tab.call("Network.setCookie", {"name": "wt2", "value": "test-session", "url": self.origin})
        return self.client.login_poll(result["key"])

    def test_qr_survives_new_client_and_rejects_wrong_or_stale_key(self):
        started = self.client.login_start()
        self.assertTrue(started["image"].startswith("data:image/png;base64,"))
        other = self.browser.BossClient(boss.PDIR, "a", self.client.config)
        self.assertEqual(other.login_poll(started["key"])["status"], "pending")
        self.assertEqual(other.login_poll("wrong")["status"], "expired")
        with other.session(login=True) as tab:
            tab.call("Network.setCookie", {"name": "wt2", "value": "new-cookie", "url": self.origin})
        self.assertEqual(other.login_poll(started["key"])["status"], "done")
        saved = boss.c.read_channel_credential(boss.PDIR, "a")
        self.assertEqual(saved["provider"], "browser-cdp-v1")
        self.assertNotIn("new-cookie", json.dumps(saved))

    def test_qr_status_text_is_detected_in_current_qr_box(self):
        started = self.client.login_start()
        with self.client.session(login=True) as tab:
            tab.evaluate("document.querySelector('.qr-tip').innerText='二维码已失效'")
        self.assertEqual(self.client.login_poll(started["key"])["status"], "expired")
        started = self.client.login_start()
        with self.client.session(login=True) as tab:
            tab.evaluate("document.querySelector('.qr-tip').innerText='扫描成功，请在手机端确认登录'")
        self.assertEqual(self.client.login_poll(started["key"])["status"], "scanned")

    def test_inbox_thread_and_send_distinguish_same_name(self):
        self.assertEqual(self.login()["status"], "done")
        items = self.client.inbox(1)["items"]
        self.assertEqual(len(items), 2)
        self.assertEqual(self.client.thread("b2", "j2")["messages"][0]["id"], "m1")
        result = self.client.send("b2", "j2", "明确回复")
        self.assertEqual(result["messageId"], "server-1")
        with self.client.session() as tab:
            self.assertEqual(tab.evaluate("window.sent"), [{"boss": "b2", "job": "j2", "text": "明确回复"}])
        with self.assertRaisesRegex(Exception, "identity|会话"):
            self.client.send("missing", "j2", "不能发出")

    def test_page_text_risk_signal_is_rejected(self):
        self.assertEqual(self.login()["status"], "done")
        with self.client.session() as tab:
            tab.navigate(self.origin + self.browser.CHAT_PATH)
            tab.evaluate("document.body.insertAdjacentHTML('beforeend', '<div id=\"risk\">操作过于频繁，请稍后再试</div>')")
        with self.assertRaisesRegex(boss.c.HttpError, "人工验证|频率限制"):
            self.client.inbox(1)

    def test_click_without_ack_is_unknown_and_never_clicked_twice(self):
        self.login()
        self.client.thread("b1", "j1")
        with self.client.session() as tab:
            tab.evaluate("window.noAck=true")
        result = self.client.send("b1", "j1", "确认不明")
        self.assertNotIn("messageId", result)
        with self.client.session() as tab:
            self.assertEqual(len(tab.evaluate("window.sent")), 1)

    def test_cookie_expiry_after_click_is_unknown_not_rejected(self):
        self.login()
        self.client.thread("b1", "j1")
        with self.client.session() as tab:
            tab.evaluate("""document.querySelector('.btn-send').addEventListener('click',()=>{
                document.cookie='wt2=; Max-Age=0; path=/';
            })""")
        with self.assertRaises(boss.c.HttpError) as error:
            self.client.send("b1", "j1", "只发一次")
        self.assertFalse(error.exception.rejected)

    def test_stale_rows_after_identity_switch_are_not_returned(self):
        self.login()
        self.client.thread("b1", "j1")
        with self.client.session() as tab:
            tab.evaluate("""document.querySelectorAll('.friend-content')[1].onclick=()=>{
              const root=document.querySelector('.chat-conversation');
              root.dataset.bossId='b2';root.dataset.jobId='j2';
            }""")
        with self.assertRaises(TimeoutError):
            self.client.thread("b2", "j2")

    def test_thread_waits_for_delayed_sidebar_render(self):
        self.login()
        with self.client.session() as tab:
            tab.evaluate("""const item=document.querySelectorAll('.friend-content')[1];
              const parent=item.parentElement;item.remove();setTimeout(()=>parent.append(item),250);""")
        self.assertEqual(self.client.thread("b2", "j2")["messages"][0]["id"], "m1")

    def test_security_verification_redirect_is_reported(self):
        self.login()
        with patch.object(self.browser, "CHAT_PATH", "/web/passport/zp/verify.html?code=36"):
            with self.assertRaisesRegex(Exception, "安全验证"):
                self.client.inbox(1)

    def test_login_redirect_is_reported_without_waiting_for_timeout(self):
        self.login()
        with self.client.session() as tab:
            tab.navigate(self.origin + self.browser.LOGIN_PATH)
        Handler.redirect_login = True
        with self.assertRaisesRegex(boss.c.HttpError, "登录态已失效"):
            self.client.inbox(1)

    def test_verification_shot_and_click_are_forwarded_to_account_browser(self):
        with patch.object(self.browser, "CHAT_PATH", "/web/passport/zp/verify.html?code=36"):
            shot = self.client.verification_shot()
        self.assertTrue(shot["verification"])
        self.assertTrue(shot["image"].startswith("data:image/png;base64,"))
        with self.client.session(login=True) as tab:
            tab.evaluate("window.__clicks=[]; document.addEventListener('click', e => window.__clicks.push([e.clientX, e.clientY]))")
        clicked = self.client.verification_click(25, 35)
        self.assertEqual(clicked["clicked"], {"x": 25.0, "y": 35.0})
        self.assertTrue(clicked["image"].startswith("data:image/png;base64,"))
        with self.client.session(login=True) as tab:
            self.assertEqual(tab.evaluate("window.__clicks"), [[25, 35]])
        with self.assertRaises(ValueError):
            self.client.verification_click("bad", 1)
        with self.assertRaises(ValueError):
            self.client.verification_click(10001, 1)

    def test_vue_identity_on_ancestor_wrapper_and_selected_list_item(self):
        self.login()
        with self.client.session() as tab:
            tab.evaluate("""(() => {
              const root=document.querySelector('.chat-conversation');
              delete root.dataset.bossId; delete root.dataset.jobId;
              root.__vue__={$props:{}, $data:{}, selectedFriend$:{}};
              const entries=[...document.querySelectorAll('.friend-content')].map(el => ({
                el, boss: el.dataset.bossId, job: el.dataset.jobId}));
              for (const {el} of entries) { delete el.dataset.bossId; delete el.dataset.jobId; el.onclick=null; }
              for (const {el, boss, job} of entries) {
                const warp=document.createElement('div');
                warp.className='friend-content-warp';
                el.parentNode.insertBefore(warp, el); warp.append(el);
                const source={encryptBossId:boss, encryptJobId:job};
                warp.__vue__={$props:{source, selected:''}};
                warp.addEventListener('click', () => {
                  for (const other of document.querySelectorAll('.user-list .friend-content-warp')) {
                    if (other.__vue__) other.__vue__.$props.selected='';
                  }
                  warp.__vue__.$props.selected = boss;
                  for (const key of Object.keys(root.__vue__.selectedFriend$)) delete root.__vue__.selectedFriend$[key];
                  Object.assign(root.__vue__.selectedFriend$, source);
                  root.querySelector('ul').innerHTML=window.rows.map(m=>
                    `<li class="message-item item-${m.sender==='me'?'myself':'friend'}"
                     data-message-id="${m.id}" data-status="${m.status||''}"><span class="text">${m.text}</span>
                     <span class="time">${m.time}</span></li>`).join('');
                });
              }
            })()""")
        items = self.client.inbox(1)["items"]
        self.assertEqual([item["bossId"] for item in items], ["b1", "b2"])
        self.assertEqual(self.client.thread("b2", "j2")["messages"][0]["id"], "m1")
        self.assertEqual(self.client.send("b2", "j2", "明确回复")["messageId"], "server-1")

    def test_missing_message_ids_are_rejected_instead_of_hashed_from_text(self):
        self.login()
        self.client.thread("b1", "j1")
        with self.client.session() as tab:
            tab.evaluate("document.querySelectorAll('.message-item').forEach(el=>delete el.dataset.messageId)")
        with self.assertRaisesRegex(RuntimeError, "稳定 ID"):
            self.client.thread("b1", "j1")

    def test_session_profiles_are_private_and_login_blocks_worker_navigation(self):
        self.client.login_start()
        with self.assertRaisesRegex(Exception, "login|登录"):
            self.client.inbox(1)
        self.assertEqual(self.client.directory.stat().st_mode & 0o777, 0o700)
        other = self.browser.BossClient(boss.PDIR, "b", self.client.config)
        self.assertNotEqual(other.directory, self.client.directory)


if __name__ == "__main__":
    unittest.main()
