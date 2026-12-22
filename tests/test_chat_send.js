const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs'), path = require('node:path'), vm = require('node:vm');
const read = file => fs.readFileSync(path.join(__dirname, '../multi_freehand/web', file), 'utf8');
const part = (text, a, b) => text.slice(text.indexOf(a), text.indexOf(b, text.indexOf(a)));
const tick = () => new Promise(resolve => setImmediate(resolve));

function setup(kind) {
  const nodes = {}, requests = [], noop = () => {};
  const node = id => nodes[id] ||= {value:'hello', style:{}, dataset:{}, textContent:'',
    disabled:false, focus:noop, addEventListener(name, fn){this[name]=fn},
    setAttribute:noop, replaceChildren(...rows){this.rows=rows},
    append(child){(this.children ||= []).push(child)}};
  const ctx = vm.createContext({window:{addEventListener:noop}, document:{
    querySelector: s => s === 'meta[name="mfh-target"]' ? {content:'',dataset:{scope:'local'}} : node(s),
    addEventListener:noop, createElement:()=>({setAttribute:noop, append(child){(this.children ||= []).push(child)}})
  }, location:{pathname:'/'}, $:node, console, URLSearchParams, Date, Map,
  requestJSON:(url, options)=>new Promise((resolve,reject)=>requests.push({url,options,resolve,reject})),
  history:{replaceState:noop}, alert:noop});
  vm.runInContext(read('backend.js'), ctx);
  if (kind === 'workbench') {
    ctx.app = {draft:false, conversationId:'A', sending:false,
      workbench:{chat:{conversationId:'A',messages:[]}}, instance:{}};
    ctx.esc = String; ctx.saveHash = noop; ctx.loadWorkbench = noop;
    const html = read('viewer.html');
    vm.runInContext(part(html, 'function messageStatus', 'function relativeTime') +
      part(html, 'function renderChat()', 'function pluginDirectory') +
      part(html, "$('composer').addEventListener('submit'", "$('input').addEventListener('keydown'"), ctx);
  } else {
    Object.assign(ctx, {api:ctx.requestJSON, controls:noop, links:noop, play:noop, poll:noop});
    const js = read('pet.js');
    vm.runInContext("let cid='A', draft=false, sending=false, signature; const account='default', q=new URLSearchParams(), think='think';" +
      part(js, 'function petMessage(', 'async function poll()') +
      part(js, "document.querySelector('form').onsubmit", 'function hideBubble()'), ctx);
  }
  return {ctx, nodes, requests, send:()=>kind === 'workbench' ?
    node('composer').submit({preventDefault:noop}) : node('form').onsubmit({preventDefault:noop}),
    log:()=> kind === 'workbench' ? node('log').innerHTML : JSON.stringify(node('log').rows)};
}

for (const kind of ['workbench', 'pet']) {
  test(`${kind}: renders sending before POST resolves and keeps accepted message until history arrives`, async () => {
    const h=setup(kind);
    if(kind==='workbench')h.ctx.loadWorkbench=()=>new Promise(()=>{});
    h.send();
    assert.match(h.log(), /hello/);
    assert.match(h.log(), /发送中|Sending/);
    h.requests[0].resolve({id:'delivery-1',conversationId:'A'}); await tick();
    assert.match(h.log(), /已接收|Accepted/);
    if(kind==='workbench')assert.equal(h.ctx.app.sending,false,'历史请求较慢时仍可继续发送');
    vm.runInContext(`globalThis.waiting = window.chatOutbox.merge('A', []);`,h.ctx);
    assert.equal(h.ctx.waiting.length,1, '旧轮询未包含消息时继续保留已接收行');
    vm.runInContext(`globalThis.rows = window.chatOutbox.merge('A', [
      {id:'turn:user:0', delivery_id:'delivery-1',role:'user',text:'hello'},
      {id:'turn:user:1', delivery_id:'another',role:'user',text:'hello'}]);`,h.ctx);
    assert.equal(h.ctx.rows.length,2, '只按投递 ID 去重，相同文本的不同消息保留');
  });
  test(`${kind}: keeps a failed message visible`, async () => {
    const h=setup(kind); h.send();
    h.requests[0].reject(new Error('offline')); await tick();
    assert.match(h.log(), /hello/);
    assert.match(h.log(), /发送失败|Failed/);
  });
}

test('workbench: a late send response does not select the conversation again or clear a new draft', async () => {
  const h=setup('workbench'); h.send();
  h.ctx.app.conversationId='B';
  h.ctx.app.workbench.chat={conversationId:'B',messages:[]};
  h.nodes.input.value='new draft';
  h.requests[0].resolve({id:'delivery-A',conversationId:'A'}); await tick();
  assert.equal(h.ctx.app.conversationId,'B');
  assert.equal(h.nodes.input.value,'new draft');
  vm.runInContext(`globalThis.a = window.chatOutbox.merge('A', []); globalThis.b = window.chatOutbox.merge('B', []);`,h.ctx);
  assert.equal(h.ctx.a.length,1);
  assert.equal(h.ctx.b.length,0);
});

test('workbench: a new conversation displays its optimistic row before history is available', async () => {
  const h=setup('workbench'); h.ctx.app.draft=true; h.ctx.app.conversationId='';
  h.send(); assert.match(h.log(), /hello/);
  h.requests[0].resolve({id:'delivery-new',conversationId:'new'}); await tick();
  assert.equal(h.ctx.app.conversationId,'new');
  assert.match(h.log(), /已接收/);
});

test('workbench: scroll-to-bottom button appears only when scrolled up and jumps to latest', () => {
  const h=setup('workbench');
  const log=h.ctx.$('log'), button=h.ctx.$('latest');
  log.scrollHeight=1000; log.clientHeight=400; log.scrollTop=100;
  log.scrollTo=options=>{ log.scrollTop=options.top; };
  vm.runInContext('updateScrollBottom()', h.ctx);
  assert.equal(button.hidden, false);
  vm.runInContext('scrollToLatest()', h.ctx);
  assert.equal(log.scrollTop, 1000);
  assert.equal(button.hidden, true);
  log.scrollHeight=400; log.clientHeight=400; log.scrollTop=0;
  vm.runInContext('updateScrollBottom()', h.ctx);
  assert.equal(button.hidden, true);
});
