import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { OUTCOME, buildFlow, dagLayout, firstProblem, fitText, fmtMs, spanLevel, stepLevel } from '../../web/runs.js';
import { translate, useDictionary } from '../../web/i18n.js';

useDictionary(JSON.parse(readFileSync(new URL('../../web/i18n/zh.json', import.meta.url), 'utf8')));

const model = (id, started, output, detail = {}, name = 'executor') => ({ id, kind: 'model', name, started, ms: 500, status: 'ok', output, detail });
const tool = (id, name, started, ms, status = 'ok', extra = {}) => ({ id, kind: 'tool', name, started, ms, status, input: `{"q": ${id}}`, output: 'ok', detail: {}, ...extra });

// Shaped like a real run: weather failed on a Chinese place name (its geocoding fetch ran inside it), worked on
// retry; the result review sent the first answer back and approved the rewrite.
const real = [
  model(1, 100, '→ weather', { said: '先查天气' }),
  tool(2, 'weather', 101, 1640, 'error'),
  tool(3, 'web_fetch', 101.01, 1600),
  model(4, 103, '→ weather'),
  tool(5, 'weather', 104, 3000),
  tool(6, 'web_fetch', 104.1, 1500),
  model(7, 108, '江门明天有雨'),
  model(8, 109, 'REJECT: 周六降雨概率说错了', { reason: 'result review' }, 'planner'),
  model(9, 120, '江门明天有雨（已更正）'),
  model(10, 121, 'ACCEPT', { reason: 'result review' }, 'planner'),
];

test('durations read naturally', () => {
  assert.equal(fmtMs(250), '250 ms');
  assert.equal(fmtMs(1500), '1.5 s');
  assert.equal(fmtMs(125000), '2 m 5 s');
});

test('a call is alarming when it failed, was refused, cut or repeated', () => {
  assert.equal(spanLevel({ status: 'ok', repeat: 1 }), '');
  assert.equal(spanLevel({ status: 'ok', repeat: 2 }), 'warn');
  assert.equal(spanLevel({ status: 'ok', repeat: 1, after_clear: true }), 'warn');
  assert.equal(spanLevel({ status: 'ok', detail: { truncated: true } }), 'warn');
  assert.equal(spanLevel({ status: 'ok', repeat: 3 }), 'crit');
  assert.equal(spanLevel({ status: 'denied' }), 'crit');
  assert.equal(spanLevel({ status: 'error' }), 'crit');
});

test('the flow: one step per model call, its tool calls under it, a call made inside another nested', () => {
  const steps = buildFlow(real);
  assert.deepEqual(steps.map((s) => s.role), ['executor', 'executor', 'executor', 'review', 'executor', 'review']);
  assert.deepEqual(steps[0].calls.map((c) => [c.span.name, c.inner.map((x) => x.span.name)]), [['weather', ['web_fetch']]]);
  assert.equal(steps[0].said, '先查天气');
  assert.equal(steps[2].answer, '江门明天有雨');
  assert.deepEqual([steps[3].verdict, steps[3].verdictReason], ['reject', '周六降雨概率说错了']);
  assert.equal(steps[5].verdict, 'accept');
  assert.equal(steps[5].answer, '');
});

test('parallel calls the model asked for stay side by side', () => {
  const steps = buildFlow([model(1, 0, '→ doc_read, doc_read'), tool(2, 'doc_read', 1, 900), tool(3, 'doc_read', 1.01, 900)]);
  assert.equal(steps[0].calls.length, 2);
  assert.ok(steps[0].calls.every((c) => !c.inner.length));
});

test('the first step that went off course is marked', () => {
  const steps = buildFlow(real);
  assert.deepEqual(steps.map(stepLevel), ['crit', '', '', 'warn', '', '']);
  assert.equal(firstProblem(steps), 0);
  assert.equal(firstProblem(buildFlow([model(1, 0, '→ x'), tool(2, 'x', 1, 1), model(3, 2, 'done')])), -1);
  const escalated = buildFlow([model(1, 0, '→ x'), tool(2, 'x', 1, 1), model(3, 2, 'done', { escalated: true, reason: 'invalid arguments for x' }, 'planner')]);
  assert.equal(firstProblem(escalated), 1);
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

test('the page reads in Chinese', () => {
  for (const o of Object.values(OUTCOME)) assert.match(translate(o.text), /[一-鿿]/);
  for (const k of ['Executor', 'Planner', 'Result review', 'Acceptance check', 'Request', '⚠ Problems start here',
    '✓ Approved the answer', '✕ Sent the answer back', 'Called', 'Answered', 'inside', 'refused']) {
    assert.match(translate(k), /[一-鿿]/, k);
  }
  assert.equal(translate('same call, time 3'), '相同调用第 3 次');
  assert.equal(translate('First trouble at step 1'), '第 1 步开始出问题');
  assert.equal(translate('Sent out 3 sub-agents'), '派出了 3 个子代理');
  assert.equal(translate('5 / 12 steps'), '5 / 12 步');
  assert.equal(translate('Runs'), '运行记录');
});

// The real finance run (2026-12-07): web_fetch on CLS was cut and read on with start=6000 a step later; a cut the
// model chose not to read past is still shown on the call, but is not "where the run went off course".
test('a cut result the model read on past is not trouble', () => {
  const cut = (id, started, input, read_on_step) => tool(id, 'web_fetch', started, 1, 'ok', { input, detail: { truncated: true }, ...(read_on_step ? { read_on_step } : {}) });
  assert.equal(spanLevel(cut(2, 1, '{"url": "a"}', 2)), '');
  assert.equal(spanLevel(cut(2, 1, '{"url": "a"}')), 'warn');
  const steps = buildFlow([model(1, 0, '→ web_fetch, web_fetch'), cut(2, 1, '{"url": "a"}'), cut(3, 1.1, '{"url": "b"}', 2),
    model(4, 2, '→ web_fetch'), tool(5, 'web_fetch', 3, 1, 'ok', { input: '{"url": "b", "start": 6000}' }), model(6, 4, 'answer')]);
  assert.deepEqual(steps.map((st) => stepLevel(st)), ['warn', '', '']);
  assert.equal(firstProblem(steps), -1);
  assert.equal(translate('result cut, read on at step 2'), '结果被截断，第 2 步接着读');
  assert.equal(translate("Step 1: web_fetch's result was cut, read on at step 2"), '第 1 步：web_fetch 的结果被截断，第 2 步接着读');
});
