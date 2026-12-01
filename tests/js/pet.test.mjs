import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { initial, reduce, animation } from '../../web/pet-state.mjs';
const { local, external, snap } = createRequire(import.meta.url)('../../desktop/security.cjs');
test('idle, thinking, background run, approval and recovery', () => {
  let s = reduce(initial(), { type: 'snapshot', threads: [{ id: 1, kind: 'main' }], running: [] });
  assert.equal(animation(s), 'idle');
  s = reduce(s, { type: 'status', busy: true }); assert.equal(animation(s), 'thinking');
  s = reduce(s, { type: 'run', thread_id: 2, running: true }); assert.equal(animation(s), 'thinking');
  s = reduce(s, { type: 'status', text: 'Working in the background', busy: true }); assert.equal(animation(s), 'dozing');
  s = reduce(s, { type: 'approval', approval: { id: 3, status: 'pending' } }); assert.equal(animation(s), 'approval');
  s = reduce(s, { type: 'approval', approval: { id: 3, status: 'allowed' } }); assert.equal(animation(s), 'dozing');
  s = reduce(s, { type: 'run', thread_id: 2, running: false });
  s = reduce(s, { type: 'status', text: 'Thinking', busy: true }); assert.equal(animation(s), 'thinking');
  s = reduce(s, { type: 'status', busy: false }); assert.equal(animation(s), 'idle');
});
test('only agent messages create a speech bubble', () => {
  let s = reduce(initial(), { type: 'message', message: { role: 'user', kind: 'text', content: 'hello' } });
  assert.equal(s.bubble, '');
  for (const kind of ['text', 'notice', 'proactive', 'options', 'workflow_plan']) {
    s = reduce(s, { type: 'message', message: { role: 'agent', kind, content: kind } }); assert.equal(s.bubble, kind);
  }
});
test('reconnection snapshot replaces stale approvals and runs', () => {
  const s = reduce({ ...initial(), approvals: [{ id: 1 }], runs: [2] }, { type: 'snapshot', threads: [], pending_approvals: [] });
  assert.deepEqual(s.approvals, []); assert.deepEqual(s.runs, []);
});
test('navigation uses exact origin and external links accept only http(s)', () => {
  assert(local('http://127.0.0.1:8765/pet.html'));
  for (const url of ['http://127.0.0.1:8765.evil.test', 'http://127.0.0.1:8766', 'https://127.0.0.1:8765', 'file:///x', 'javascript:alert(1)']) assert(!local(url));
  assert(external('https://example.com')); assert(!external('file:///x')); assert(!external('javascript:alert(1)'));
});
test('snap clamps windows to work area including negative monitor coordinates', () => {
  assert.deepEqual(snap({ x: -995, y: 15, width: 160, height: 160 }, { x: -1000, y: 0, width: 1000, height: 800 }), { x: -1000, y: 0 });
  assert.deepEqual(snap({ x: 9999, y: 9999, width: 400, height: 570 }, { x: 0, y: 0, width: 1000, height: 800 }), { x: 600, y: 230 });
});
