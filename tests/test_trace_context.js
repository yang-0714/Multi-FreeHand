const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

test('本轮保留历史结果，并在选中步骤的输出后显示该步骤的各个工具结果', () => {
  const html = fs.readFileSync(path.join(__dirname, '../multi_freehand/web/viewer.html'), 'utf8');
  const ctx = { contextAssembly: context => ({ parts: context.outputSegments }) };
  vm.runInNewContext(html.slice(html.indexOf('function deltaContextParts('),
    html.indexOf('function selectableParts(')), ctx);
  const segment = (key, role) => ({ key, role, tokens: 3 });
  const output = { ...segment('output:0', 'assistant'), output: true };
  const results = ['result:0', 'result:1'].map(key => segment(key, 'tool'));
  const context = { turnSegments: [segment('turn:0', 'tool')], outputSegments: [output],
    stepSegments: [segment('step:0', 'user'), output, ...results] };
  assert.deepEqual(Array.from(ctx.turnContextParts(context), p => p.key),
    ['turn:0', 'output:0', 'result:0', 'result:1']);
  context.stepSegments = [output];
  assert.deepEqual(Array.from(ctx.turnContextParts(context), p => p.key), ['turn:0', 'output:0']);
});
