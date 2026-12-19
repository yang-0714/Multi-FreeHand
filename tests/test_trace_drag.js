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
    state, window: overview, $: () => overview, MIN_RANGE: 60000,
    document: { body: { classList: { add: noop, remove: noop } } },
    requestAnimationFrame: () => 1, cancelAnimationFrame: noop, clearTimeout, setTimeout,
    ingest: snapshot => renders.push(snapshot), renderTrace: noop, renderAll: noop, saveHash: noop,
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
  assert.deepEqual(requests.map(r => r.url),
    ['api/snapshot?start=250000&end=550000', 'api/steps?start=250000&end=550000']);
  drag();
  await respond(0, '旧');
  assert.deepEqual(renders, []);
  assert.deepEqual(requests.slice(2).map(r => r.url),
    ['api/snapshot?start=100000&end=400000', 'api/steps?start=100000&end=400000']);
  await respond(2, '新');
  assert.deepEqual(renders, ['新']);
});
