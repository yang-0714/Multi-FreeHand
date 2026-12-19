const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

function loadDetailsContext(storage) {
  const html = fs.readFileSync(path.join(__dirname, '../multi_freehand/web/viewer.html'), 'utf8');
  const start = html.indexOf('var DETAIL_FOLDS_STORAGE');
  const end = html.indexOf('function metaRows(rows)', start);
  assert.ok(start >= 0 && end > start);
  const nodes = () => ([
    { open: false, className: 'step-card', children: [{ tagName: 'SUMMARY', textContent: 'Step 1' }],
      getAttribute: name => (name === 'data-step' ? 's1' : null), closest: () => null },
    { open: false, className: 'fold-card', children: [{ tagName: 'SUMMARY', textContent: 'Turn 1' }],
      getAttribute: name => (name === 'data-turn-fold' ? 't1' : null), closest: () => null },
  ]);
  const content = {
    hidden: false, scrollTop: 0, writes: 0, nodeList: [], style: {},
    get innerHTML() { return this.html || ''; },
    set innerHTML(value) { this.html = value; this.writes += 1; this.nodeList = nodes(); this.scrollTop = 0; },
    querySelectorAll(selector) { return selector === 'details' ? this.nodeList : []; },
  };
  const noop = () => {};
  const elements = {
    turnDetails: { hidden: true, style: {} },
    detailSplitter: { hidden: true },
    detailsTitle: {},
    detailsTiming: {},
    detailsContent: content,
  };
  const state = {
    selection: { kind: 'turn', id: 't1', laneId: 'line1' },
    detailSelectionKey: '', detailSignature: '', detailFolds: {},
    snapshot: { state: { lines: { line1: { lineId: 'line1' } }, turns: {
      t1: { startedAt: 0, completedAt: 1000 }, t2: { startedAt: 2000, completedAt: 3000 },
    } } },
    generatedAt: 1000, height: 340, content: 'turn t1',
  };
  const context = vm.createContext({
    state, document: { querySelector: () => ({ content: 'scope' }) }, sessionStorage: storage,
    $: id => elements[id], laneName: () => 'Agent', clock: () => '00:00', duration: () => '1s',
    turnDetail: () => state.content, paintAllStepSelections: noop,
  });
  vm.runInContext(html.slice(start, end), context);
  return { context, state, content, elements };
}

function fakeStorage() {
  const values = new Map();
  return {
    getItem: key => (values.has(key) ? values.get(key) : null),
    setItem: (key, value) => values.set(key, String(value)),
    dump: () => Object.fromEntries(values),
  };
}

test('详情内容未变化时不重建 DOM，变化时保留展开状态与滚动位置', () => {
  const storage = fakeStorage();
  const { context, state, content } = loadDetailsContext(storage);
  context.renderDetails();
  assert.equal(content.writes, 1);
  content.nodeList[0].open = true;
  content.nodeList[1].open = true;
  content.scrollTop = 42;
  context.renderDetails();
  assert.equal(content.writes, 1);
  assert.equal(content.nodeList[0].open, true);
  state.content = 'turn t1 updated';
  context.renderDetails();
  assert.equal(content.writes, 2);
  assert.equal(content.nodeList[0].open, true);
  assert.equal(content.nodeList[1].open, true);
  assert.equal(content.scrollTop, 42);
  state.selection = { kind: 'turn', id: 't2', laneId: 'line1' };
  state.content = 'turn t2';
  context.renderDetails();
  assert.equal(content.nodeList[0].open, false);
  assert.equal(content.scrollTop, 0);
  state.selection = { kind: 'turn', id: 't1', laneId: 'line1' };
  state.content = 'turn t1 updated';
  context.renderDetails();
  assert.equal(content.nodeList[0].open, true);
  assert.equal(content.nodeList[1].open, true);
  assert.equal(JSON.parse(storage.dump()['mfh.detail-folds.scope'])['turn|line1|t1']['step:s1#1'], true);
});

test('页面重新打开后按会话恢复展开的组件', () => {
  const storage = fakeStorage();
  const first = loadDetailsContext(storage);
  first.context.renderDetails();
  first.content.nodeList[0].open = true;
  first.context.renderDetails();
  const second = loadDetailsContext(storage);
  second.context.renderDetails();
  assert.equal(second.content.writes, 1);
  assert.equal(second.content.nodeList[0].open, true);
  assert.equal(second.content.nodeList[1].open, false);
});
