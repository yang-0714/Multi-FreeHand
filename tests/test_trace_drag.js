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
    ['api/snapshot?start=250000&end=550000&sync=1', 'api/steps?start=250000&end=550000&sync=1']);
  drag();
  assert.equal(requests.length, 4, '最新窗口立即请求，不等待旧响应');
  requests[2].resolve({ok: true, json: async () => ({snapshot:'新'})});
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(renders, ['新'], '快照不等待步骤日志');
  await respond(0, '旧');
  assert.deepEqual(renders, ['新']);
  assert.deepEqual(requests.slice(2).map(r => r.url),
    ['api/snapshot?start=100000&end=400000&sync=1', 'api/steps?start=100000&end=400000&sync=1']);
  await respond(2, '新');
  assert.deepEqual(renders, ['新']);
});

test('缩放、连续平移及回看复用完整窗口，实时跟随仍更新', async () => {
  const html = fs.readFileSync(path.join(__dirname, '../multi_freehand/web/viewer.html'), 'utf8');
  const source = html.slice(html.indexOf('var gestureFrame'), html.indexOf("$('newConversation').addEventListener"));
  const state = {updating:true, follow:true, minutes:5, range:{}, domain:{start:700000,end:1000000}};
  let calls = 0, now = 1000000;
  const noop = () => {};
  const ctx = vm.createContext({state, AbortController, Date:{now:()=>now}, $:()=>({}),
    ingest:s=>state.snapshot=s, renderAll:noop, repairSelection:noop,
    instanceFetch:async url=>{
      calls++;
      const name = url.split('?')[1];
      const window = name.startsWith('minutes') ? {start:100000,end:1000000} : {start:-600000,end:900000};
      return {ok:true,json:async()=>({snapshot:name,lines:{line:[name]},window,generatedAt:1000000})};
    }});
  vm.runInContext(source,ctx);
  await ctx.load(true);
  state.follow=false;
  await ctx.load(true,true);
  assert.equal(calls,2,'从跟随切到同范围不取数');
  state.domain={start:0,end:300000};
  await ctx.load(true,true);
  assert.equal(calls,4);
  state.domain={start:-30000,end:270000};
  await ctx.load(true,true);
  assert.equal(calls,4,'小幅越过原边界时使用预取数据');
  state.domain={start:720000,end:960000};
  await ctx.load(true,true);
  assert.equal(calls,4);
  assert.equal(state.snapshot,'minutes=5&sync=1');
  assert.deepEqual(state.steps.line,['minutes=5&sync=1']);
  state.domain={start:110000,end:300000};
  now+=61000;
  await ctx.load(false);
  assert.equal(calls,6,'过期历史定期校验');
  state.follow=true;
  await ctx.load(false);
  assert.equal(calls,8);
});

test('实时轮询带上各自的版本，合并迟到的更新、删除和新步骤，不改旧缓存', async () => {
  const html=fs.readFileSync(path.join(__dirname,'../multi_freehand/web/viewer.html'),'utf8');
  const source=html.slice(html.indexOf('var gestureFrame'),html.indexOf("$('newConversation').addEventListener"));
  const state={updating:true,follow:true,minutes:5}, urls=[];
  const step=(id,n,status)=>({id,lineId:'a',start:n,step:n,status});
  const rows=[step('expired',1,'done'),step('active',2,'running')];
  const replies=[
    {version:'s1',snapshot:{state:{messages:{old:{},keep:{}}}},generatedAt:900000},
    {version:'t1',lines:{a:rows},generatedAt:900000},
    {base:'s1',version:'s2',meta:{},delta:{messages:{drop:['old'],put:{new:{}}}},generatedAt:905000},
    {base:'t1',version:'t2',meta:{errors:{}},delta:{steps:{drop:['expired'],
      put:{new:step('new',3,'running'),active:step('active',2,'done')}}},generatedAt:905000}
  ];
  const noop=()=>{};
  const ctx=vm.createContext({state, AbortController,$:()=>({}),renderAll:noop,repairSelection:noop,
    ingest:s=>state.snapshot=s,instanceFetch:async url=>{urls.push(url);const p=replies.shift();
      return {ok:true,json:async()=>({...p,window:{start:p.generatedAt-900000,end:p.generatedAt}})};}});
  vm.runInContext(source,ctx);
  await ctx.load(false);
  const base=ctx.displayedTracePage;
  await ctx.load(false);
  assert.match(urls[2], /since=s1$/);assert.match(urls[3], /since=t1$/);
  assert.deepEqual(Object.keys(state.snapshot.state.messages).sort(),['keep','new']);
  assert.deepEqual(Array.from(state.steps.a,s=>[s.id,s.status]),[['active','done'],['new','running']]);
  assert.equal(base.steps.a[1].status,'running');
  assert.ok(base.snapshot.state.messages.old);
});

test('右侧只返回六分钟时，第七分钟重新增量请求；缓存取两个响应的交集', async () => {
  const html=fs.readFileSync(path.join(__dirname,'../multi_freehand/web/viewer.html'),'utf8');
  const source=html.slice(html.indexOf('var gestureFrame'),html.indexOf("$('newConversation').addEventListener"));
  const minute=60000, urls=[], noop=()=>{};
  const state={updating:true, follow:false, range:{}, domain:{start:20*minute,end:25*minute}};
  const ctx=vm.createContext({state, AbortController,$:()=>({}),renderAll:noop,repairSelection:noop,ingest:noop,
    instanceFetch:async url=>{
      urls.push(url);
      const snapshot=url.startsWith('api/snapshot'),at=(snapshot?32:31)*minute;
      return {ok:true,json:async()=>({snapshot:{state:{}},lines:{},version:snapshot?'s1':'t1',
        generatedAt:at,window:{start:10*minute,end:at}})};
    }});
  vm.runInContext(source,ctx);
  await ctx.load(true,true);
  state.domain={start:10*minute,end:31*minute};
  await ctx.load(true,true);
  assert.equal(urls.length,2);
  state.domain.end=32*minute;
  await ctx.load(true,true);
  assert.equal(urls.length,4);
  assert.match(urls[2],/since=s1$/);assert.match(urls[3],/since=t1$/);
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
