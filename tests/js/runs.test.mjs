import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { OUTCOME, dagLayout, fitText, flagText, fmtMs, spanLevel, timelineBars } from '../../web/runs.js';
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

test('overlapping spans get their own row, so a failed call is not hidden under the call it made', () => {
  const run = { started: 100, ended: 110, spans: [
    { kind: 'tool', started: 101, ms: 1600, status: 'error' },   // weather, failed
    { kind: 'tool', started: 101, ms: 1600, status: 'ok' },      // web_fetch inside it
    { kind: 'tool', started: 103, ms: 1000, status: 'ok' },      // later call: back on the first row
    { kind: 'model', started: 101, ms: 500, status: 'ok' },      // other lane, own rows
  ] };
  assert.deepEqual(timelineBars(run).map((b) => [b.lane, b.row, b.level]),
    [['tool', 0, 'crit'], ['tool', 1, ''], ['tool', 0, ''], ['model', 0, '']]);
});

test('the run outcome and recovered problems read clearly in Chinese', () => {
  assert.equal(translate(flagText({ kind: 'error', step: 1, name: 'weather', recovered_step: 2 })), '第 1 步：weather 出错，第 2 步重试成功');
  assert.equal(translate(flagText({ kind: 'error', step: 1, name: 'weather', recovered_step: null })), '第 1 步：weather 出错');
  assert.equal(translate(flagText({ kind: 'review', step: 4, reason: '周六降雨概率说错了' })), '第 4 步：结果审查打回重写（周六降雨概率说错了）');
  assert.equal(translate(flagText({ kind: 'acceptance', step: 3, reason: 'x' })), '第 3 步：验收检查认为目标还没完成（x）');
  for (const o of Object.values(OUTCOME)) assert.match(translate(o.text), /[一-鿿]/);
  assert.equal(translate('5 / 12 steps'), '5 / 12 步');
  assert.equal(translate('8 steps, 10 model / 6 tool calls, 146716 tokens, 1 m 10 s'), '8 步，模型调用 10 次 / 工具调用 6 次，146716 token，1 m 10 s');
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
