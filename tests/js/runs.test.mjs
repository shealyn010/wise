import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { dagLayout, fitText, flagText, fmtMs, spanLevel, timelineBars } from '../../web/runs.js';
import { translate, useDictionary } from '../../web/i18n.js';

useDictionary(JSON.parse(readFileSync(new URL('../../web/i18n/zh.json', import.meta.url), 'utf8')));

test('durations read naturally', () => {
  assert.equal(fmtMs(250), '250 ms');
  assert.equal(fmtMs(1500), '1.5 s');
  assert.equal(fmtMs(125000), '2 m 5 s');
});

test('a span is alarming when it failed, was refused or is the third identical call', () => {
  assert.equal(spanLevel({ status: 'ok', repeat: 1 }), '');
  assert.equal(spanLevel({ status: 'ok', repeat: 2 }), 'warn');
  assert.equal(spanLevel({ status: 'ok', repeat: 1, after_clear: true }), 'warn');
  assert.equal(spanLevel({ status: 'ok', detail: { truncated: true } }), 'warn');
  assert.equal(spanLevel({ status: 'ok', repeat: 3 }), 'crit');
  assert.equal(spanLevel({ status: 'denied' }), 'crit');
  assert.equal(spanLevel({ status: 'error' }), 'crit');
});

test('timeline bars sit on the run axis and short spans stay visible', () => {
  const run = { started: 100, ended: 110, spans: [
    { kind: 'model', started: 100, ms: 5000, status: 'ok' },
    { kind: 'tool', started: 105, ms: 1, status: 'ok', repeat: 2 },
  ] };
  const [a, b] = timelineBars(run);
  assert.deepEqual([a.lane, a.left, a.width], ['model', 0, 50]);
  assert.equal(b.lane, 'tool');
  assert.equal(b.left, 50);
  assert.equal(b.width, 0.4);
  assert.equal(b.level, 'warn');
});

test('node labels are shortened by display width, so Chinese text stays inside the box', () => {
  assert.equal(fitText('short', 26), 'short');
  assert.equal(fitText('a'.repeat(30), 10), `${'a'.repeat(9)}…`);
  assert.equal(fitText('在用户可访问文件夹中打开', 10), '在用户可…');
  assert.equal(fitText('ab中文', 6), 'ab中文');
});

test('the graph puts a step right of what it depends on', () => {
  const { pos, width, height } = dagLayout([
    { node_id: 'a', level: 0 }, { node_id: 'b', level: 0 }, { node_id: 'c', level: 1 },
  ]);
  assert.ok(pos.c.x > pos.a.x && pos.a.x === pos.b.x && pos.b.y > pos.a.y);
  assert.ok(width > pos.c.x && height > pos.b.y);
});

test('flags are translated, and tool names stay as they are', () => {
  assert.equal(translate(flagText({ kind: 'repeat', name: 'doc_read', n: 3 })), 'doc_read 以相同参数调用了 3 次');
  assert.equal(translate(flagText({ kind: 'step_limit', n: 12 })), '到了步数上限（12）');
  assert.equal(translate(flagText({ kind: 'escalation', step: 4, reason: 'repeated identical call to x' })),
    '第 4 步：交给规划模型（repeated identical call to x）');
  assert.equal(translate(flagText({ kind: 'denied', step: 2, name: 'mail_send' })), '第 2 步：mail_send 被拒绝');
  assert.equal(translate(flagText({ kind: 'truncated', step: 5, name: 'web_fetch' })), '第 5 步：web_fetch 的结果被截断');
  assert.equal(translate(flagText({ kind: 'after_clear', n: 2 })), '2 次调用在压缩清掉原结果后又重复了');
  assert.equal(translate('Runs'), '运行记录');
  assert.equal(translate('Parallelism'), '并行度');
});
