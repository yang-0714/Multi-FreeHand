const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs'), path = require('node:path'), vm = require('node:vm');

test('switching shows cached history immediately and ignores an obsolete poll', async () => {
  const html = fs.readFileSync(path.join(__dirname, '../multi_freehand/web/viewer.html'), 'utf8');
  const part = (a,b) => html.slice(html.indexOf(a), html.indexOf(b,html.indexOf(a)));
  const requests = [], noop = () => {}, app = {workspace:'chat', conversationId:'A', instance:{}};
  const ctx = {app, document:{hidden:false}, $:()=>({}), requestJSON:url=>new Promise(resolve=>requests.push({url,resolve})),
    setWorkspace:()=>ctx.loadWorkbench(), renderConversations:noop, renderChat:noop, applyInstanceState:noop,
    renderAgentSettings:noop, renderRuntimeSettings:noop, renderModelCredential:noop, renderPlugins:noop, renderChannelDialog:noop,
    applyRuntimeSnapshot:noop};
  vm.createContext(ctx);
  vm.runInContext(part('const recentChats', 'function setWorkspace') + part('function selectConversation','function deleteConversation') +
    part('function loadWorkbench','function pluginOf'), ctx);
  function snapshot(id,text) {
    return {chat:{conversationId:id, account:'default', messages:[text]}, conversations:[{id:'A'},{id:'B'},{id:'C'}]};
  }
  const first=ctx.loadWorkbench(); requests[0].resolve(snapshot('A','first')); await first;
  assert.match(requests[1].url,/conversation=B/);
  const obsolete=ctx.loadWorkbench();
  ctx.selectConversation('B');
  const loadingB=app.loading;
  assert.equal(app.workbench.chat.conversationId,'B');
  assert.equal(app.workbench.chat.loading,true);
  assert.equal(requests.length,3); // joins the prefetch
  requests[1].resolve(snapshot('B','second')); await loadingB;
  requests[2].resolve(snapshot('A','obsolete')); await obsolete;
  assert.equal(app.conversationId,'B');
  ctx.selectConversation('A');
  assert.equal(app.workbench.chat.messages[0],'first');
  ctx.selectConversation('C');
  const current=app.loading;
  requests[3].resolve(snapshot('A','late')); await new Promise(resolve=>setImmediate(resolve));
  assert.equal(app.loading,current);
  assert.equal(app.workbench.chat.conversationId,'C');
  requests[4].resolve(snapshot('C','third')); await current;
  assert.equal(app.workbench.chat.messages[0],'third');
});
