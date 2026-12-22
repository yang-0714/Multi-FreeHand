// 页面适配独立于渠道协议。身份无法唯一核对时停止，不按姓名或列表下标猜测。
const visible = el => !!el && el.getBoundingClientRect().width > 0 && el.getBoundingClientRect().height > 0;
function vueValues(el) {
  const values = [];
  // 当前列表把 Vue 实例挂在 .friend-content 的祖先节点（.friend-content-warp / li）上。
  for (let node = el, level = 0; node && level < 3; node = node.parentElement, level++) {
    values.push(node.dataset);
    const vm = node.__vue__;
    if (vm) values.push(vm.$props, vm.$data, vm.selectedFriend$, vm.selectedFriend);
    const component = node.__vueParentComponent;
    if (component) values.push(component.props, component.data, component.setupState);
  }
  return values;
}
function objects(el) {
  const result = [], visited = new Set();
  function walk(value, depth) {
    if (!value || typeof value !== 'object' || Array.isArray(value) || visited.has(value) || depth > 3) return;
    visited.add(value); result.push(value);
    for (const key of ['friend', 'friendInfo', 'boss', 'bossInfo', 'jobInfo', 'item', 'data', 'source',
      'message', 'msg', 'currentFriend', 'currentChat', 'chatInfo', 'selectedFriend']) walk(value[key], depth + 1);
  }
  vueValues(el).forEach(v => walk(v, 0));
  return result;
}
function identity(el) {
  for (const v of objects(el)) {
    const boss = v.encryptBossId || v.bossId;
    const job = v.encryptJobId || v.jobId || v.jobInfo?.encryptJobId || v.jobInfo?.jobId;
    if (boss && job) return [String(boss), String(job)];
  }
  return null;
}
function matches(el, boss, job) {
  const pair = identity(el);
  return pair && pair[0] === boss && pair[1] === job;
}
function conversation(boss, job) {
  const root = document.querySelector('.chat-conversation');
  if (root && (matches(root, boss, job) || matches(root.parentElement, boss, job))) return root;
  if (root) {
    // 当前页面把选中会话记录在左侧列表项的 Vue props（source + selected）上。
    const selected = [...document.querySelectorAll('.user-list .friend-content-warp, .user-list .friend-content')]
      .filter(el => {
        const vm = el.__vue__ || el.closest('.friend-content-warp')?.__vue__;
        return !!vm?.$props?.selected && matches(el, boss, job);
      });
    if (selected.length === 1) return root;
  }
  throw Error('无法核对当前会话 identity；页面版本可能发生变化');
}
function rows(root) {
  return Array.from(root.querySelectorAll('.message-item, li.item-friend, li.item-myself, li.item-system'))
    .filter(el => !el.parentElement.closest('.message-item, li.item-friend, li.item-myself, li.item-system'))
    .map(el => {
      const models = objects(el);
      const model = models.find(v => v.msgId || v.messageId || v.mid || v.msgid) || {};
      const id = el.dataset.messageId || el.dataset.msgId || model.msgId || model.messageId || model.mid || model.msgid;
      const cls = String(el.className);
      const sender = /myself|self|mine/.test(cls) ? 'me' : /system|notice/.test(cls) ? 'system' : 'hr';
      const text = (el.querySelector('.text, .msg-text, .message-text, .content, p') || el).innerText.trim();
      const status = String(el.dataset.status || model.sendStatus || model.status || '').toLowerCase();
      return {id: id == null ? '' : String(id), sender, text,
        time: (el.querySelector('.time, .msg-time')?.innerText || '').trim(),
        confirmed: ['sent', 'success', 'delivered'].includes(status),
        failed: /fail|error/.test(status) || !!el.querySelector('.send-fail, .send-error')};
    });
}
function readThread(boss, job) {
  const root = conversation(boss, job);
  const messages = rows(root);
  if (messages.some(m => !m.id)) throw Error('消息缺少稳定 ID；无法可靠去重，请检查页面适配');
  return {messages, visibleOnly: true};
}
function openThread(boss, job) {
  const found = Array.from(document.querySelectorAll('.user-list .friend-content')).filter(el => matches(el, boss, job));
  if (found.length !== 1) throw Error('会话 identity missing or ambiguous；请先在浏览器加载该会话');
  found[0].click();
  return true;
}
function sendText(boss, job, text) {
  const root = conversation(boss, job);
  const editors = Array.from(root.querySelectorAll('#chat-input, [contenteditable="true"], textarea')).filter(visible);
  const buttons = Array.from(root.querySelectorAll('.btn-send, button, a.btn'))
    .filter(el => visible(el) && (el.classList.contains('btn-send') || el.innerText.trim() === '发送'));
  if (editors.length !== 1 || buttons.length !== 1) throw Error('未找到唯一输入框和发送按钮');
  const editor = editors[0], button = buttons[0];
  editor.focus();
  if (editor.tagName === 'TEXTAREA' || editor.tagName === 'INPUT') {
    const proto = editor.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
    Object.getOwnPropertyDescriptor(proto, 'value').set.call(editor, text);
  } else {
    editor.textContent = text;
  }
  editor.dispatchEvent(new InputEvent('input', {bubbles: true, inputType: 'insertText', data: text}));
  if (button.disabled || button.classList.contains('disabled')) throw Error('发送按钮不可用');
  conversation(boss, job);
  button.click();
  return {clicked: true};
}
