// 用实际拖动处理器和可控的 HTTP 响应验证手动窗口。
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

test('拖动完整窗口，暂停更新时也加载新范围，并忽略上一次拖动的响应', async () => {
  const html = fs.readFileSync(path.join(__dirname, '../multi_freehand/web/viewer.html'), 'utf8');
  function section(start, end) {
    const a = html.indexOf(start), b = html.indexOf(end, a);
    assert.ok(a >= 0 && b > a);
    return html.slice(a, b);
  }
  const state = { follow: true, updating: false, minutes: 5,
    range: { start: 400000, end: 700000 }, domain: { start: 400000, end: 700000 } };
  const events = {}, requests = [], renders = [];
  const overview = {
    addEventListener: (name, fn) => events[name] = fn,
    getBoundingClientRect: () => ({ width: 300 }),
  };
  const noop = () => {};
  const ctx = vm.createContext({
    state, window: overview, $: () => overview, MIN_RANGE: 60000, AbortController,
    document: { body: { classList: { add: noop, remove: noop } } },
    requestAnimationFrame: () => 1, cancelAnimationFrame: noop, clearTimeout, setTimeout,
    ingest: snapshot => renders.push(snapshot), renderTrace: noop, renderAll: noop, saveHash: noop, repairSelection: noop,
    instanceFetch: url => new Promise(resolve => requests.push({ url, resolve })),
  });
  vm.runInContext(section('var gestureFrame', "$('newConversation').addEventListener") +
    section('(function setupDrag()', '(function setupGestures()'), ctx);
  function drag() {
    events.pointerdown({ clientX: 300, preventDefault: noop });
    events.pointermove({ clientX: 150 });
    events.pointerup();
  }
  function respond(offset, snapshot) {
    for (const [index, body] of [{ snapshot }, { lines: {} }].entries()) {
      requests[offset + index].resolve({ ok: true, json: async () => body });
    }
    return new Promise(resolve => setImmediate(resolve));
  }
  drag();
  assert.match(overview.textContent, /加载/);
  assert.deepEqual(requests.map(r => r.url),
    ['api/snapshot?start=250000&end=550000', 'api/steps?start=250000&end=550000']);
  drag();
  assert.equal(requests.length, 4, '最新窗口立即请求，不等待旧响应');
  requests[2].resolve({ok: true, json: async () => ({snapshot:'新'})});
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(renders, ['新'], '快照不等待步骤日志');
  await respond(0, '旧');
  assert.deepEqual(renders, ['新']);
  assert.deepEqual(requests.slice(2).map(r => r.url),
    ['api/snapshot?start=100000&end=400000', 'api/steps?start=100000&end=400000']);
  await respond(2, '新');
  assert.deepEqual(renders, ['新']);
});

test('Trace uses request identity, accepts steps first, and settles errors without waiting for an old request', async () => {
  const html = fs.readFileSync(path.join(__dirname, '../multi_freehand/web/viewer.html'), 'utf8');
  const source = html.slice(html.indexOf('var gestureFrame'), html.indexOf("$('newConversation').addEventListener"));
  const state = {updating:true,follow:false,range:{},domain:{start:1,end:2},steps:{}};
  const requests=[], renders=[], status={};
  const noop=()=>{};
  const ctx=vm.createContext({state, AbortController, $:()=>status,
    instanceFetch:(url, options)=>new Promise((resolve,reject)=>requests.push({url,options,resolve,reject})),
    ingest:s=>renders.push(s),renderAll:noop,repairSelection:noop});
  vm.runInContext(source,ctx);
  const tick=()=>new Promise(resolve=>setImmediate(resolve));
  const respond=(i,body)=>requests[i].resolve({ok:true,json:async()=>body});
  const first=ctx.load(true);
  assert.equal(ctx.load(false),first, '同一窗口轮询复用请求');
  state.domain={start:3,end:4};ctx.load(true);
  assert.equal(requests[0].options.signal.aborted,true);
  state.domain={start:1,end:2};const latest=ctx.load(true);
  respond(0,{snapshot:'old A'});respond(1,{lines:{old:[]}});
  await first;
  assert.deepEqual(renders,[]);
  assert.equal(state.loading,true, '旧请求不能清除最新请求的加载状态');
  respond(5,{lines:{new:[{id:'step'}]}});await tick();
  assert.deepEqual(renders,[]);
  respond(4,{snapshot:'new A'});await latest;
  assert.deepEqual(renders,['new A']);
  assert.equal(state.steps.new[0].id,'step');
  const failed=ctx.load(true);
  respond(6,{snapshot:'partial'});
  requests[7].reject(new Error('steps unavailable'));await failed;
  assert.equal(state.stepsError,'步骤读取失败');
  assert.equal(state.loading,false);
  const noSnapshot=ctx.load(true);
  requests[8].reject(new Error('offline'));respond(9,{lines:{}});
  await noSnapshot;
  assert.match(status.textContent,/offline/);
  assert.equal(state.loading,false);
});

test('Trace preserves selected steps until step loading finishes, then safely clears missing selections', () => {
  const html=fs.readFileSync(path.join(__dirname, '../multi_freehand/web/viewer.html'),'utf8');
  const state={stepsLoading:true,selection:{kind:'step',id:'step',laneId:'line'},
    snapshot:{state:{lines:{line:{}},turns:{},messages:{}}}};
  const ctx=vm.createContext({state,findStep:()=>null,findLoop:()=>null,findInfo:()=>null});
  vm.runInContext(html.slice(html.indexOf('function repairSelection()'),html.indexOf('var DETAIL_FOLDS_STORAGE')),ctx);
  ctx.repairSelection();
  assert.equal(state.selection.id,'step');
  state.stepsLoading=false;ctx.repairSelection();
  assert.equal(state.selection,null);
  state.selection={kind:'turn',id:'missing',laneId:'line'};
  assert.doesNotThrow(()=>ctx.repairSelection());
  assert.equal(state.selection,null);
});
