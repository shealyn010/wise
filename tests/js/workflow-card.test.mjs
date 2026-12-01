import test from 'node:test';
import assert from 'node:assert/strict';
import { hydrateWorkflowCard } from '../../web/workflow-card.js';
import { translate, useDictionary } from '../../web/i18n.js';
import { readFileSync } from 'node:fs';

class Element {
  constructor(tag) { this.tag = tag; this.children = []; this.dataset = {}; }
  append(...items) { this.children.push(...items); }
  replaceChildren() { this.children = []; }
  querySelectorAll() { return this.children.filter(x => x.tag === 'button'); }
}
globalThis.document = { createElement: tag => new Element(tag) };
const card = () => {
  const box = new Element('div'); box.dataset.wfCard = '7';
  box.row = new Element('div'); box.querySelector = () => box.row;
  return box;
};
useDictionary(JSON.parse(readFileSync(new URL('../../web/i18n/zh.json', import.meta.url))));

test('plan controls require a click, send a boolean decision once, and display the final Chinese status', async () => {
  for (const approve of [true, false]) {
    const box = card(), calls = [];
    let status = 'waiting';
    const api = async (path, method, body) => {
      calls.push({ path, method, body });
      if (method === 'POST') status = approve ? 'running' : 'cancelled';
      return { id: 7, status };
    };
    await hydrateWorkflowCard(box, api, translate);
    assert.equal(calls.length, 1); // rendering a model-authored plan cannot approve it
    assert.deepEqual(box.row.children.map(b => b.textContent), ['执行', '取消']);
    const buttons = [...box.row.children];
    const clicked = buttons[approve ? 0 : 1].onclick();
    assert(buttons.every(b => b.disabled));
    await clicked;
    assert.deepEqual(calls.filter(c => c.method === 'POST'), [
      { path: '/api/workflows/7/resume', method: 'POST', body: { approve } },
    ]);
    assert.equal(box.row.children[0].textContent, translate(approve ? 'Running' : 'Cancelled'));
  }
});

test('older refresh cannot bring Run buttons back after a terminal SSE update', async () => {
  const box = card(); let finishOld;
  const old = hydrateWorkflowCard(box, () => new Promise(resolve => { finishOld = resolve; }));
  await hydrateWorkflowCard(box, async () => ({ status: 'done' }));
  finishOld({ status: 'waiting' }); await old;
  assert.equal(box.row.children.length, 1);
  assert.equal(box.row.children[0].textContent, 'Done');
});

test('failed decision reports the error and restores the controls for retry', async () => {
  const box = card(), errors = [];
  const api = async (_path, method) => {
    if (method === 'POST') throw new Error('offline');
    return { status: 'waiting' };
  };
  await hydrateWorkflowCard(box, api, s => s, e => errors.push(e.message));
  await box.row.children[0].onclick();
  assert.deepEqual(errors, ['offline']);
  assert.equal(box.row.children.length, 2);
  assert(box.row.children.every(b => !b.disabled));
});
