const test = require('node:test');
const assert = require('node:assert');
const { local, external, frameAllowed, setOrigin, origin } = require('../../desktop/security.cjs');

test('frames may only navigate within the Wisp origin', () => {
  assert.ok(frameAllowed('http://127.0.0.1:8765/a/3'));
  assert.ok(frameAllowed('about:blank'));
  assert.ok(!frameAllowed('https://evil.example/?data=secret'));
  assert.ok(!frameAllowed('http://127.0.0.1:9999/'));
  assert.ok(!frameAllowed('http://localhost:8765/'));
  assert.ok(!frameAllowed('javascript:alert(1)'));
  assert.ok(!frameAllowed('not a url'));
});

test('external links open only for http(s)', () => {
  assert.ok(external('https://example.com'));
  assert.ok(!external('file:///C:/Windows'));
  assert.ok(!external('javascript:alert(1)'));
  assert.ok(local('http://127.0.0.1:8765/#/goals'));
});

test('the origin follows the port the desktop app picked', () => {
  setOrigin(49123);
  assert.equal(origin(), 'http://127.0.0.1:49123');
  assert.ok(local('http://127.0.0.1:49123/pet.html'));
  assert.ok(!local('http://127.0.0.1:8765/pet.html'));
  assert.ok(frameAllowed('http://127.0.0.1:49123/a/1') && !frameAllowed('http://127.0.0.1:8765/a/1'));
  assert.throws(() => setOrigin(80));
  setOrigin(8765);
});

test('resizing keeps the spirit (bottom-right corner) in place', () => {
  const { grow } = require('../../desktop/security.cjs');
  assert.deepEqual(grow({ x: 1000, y: 700, width: 160, height: 160 }, 300, 250), { x: 860, y: 610, width: 300, height: 250 });
  assert.deepEqual(grow({ x: 860, y: 610, width: 300, height: 250 }, 160, 160), { x: 1000, y: 700, width: 160, height: 160 });
});

test('desktop backend uses DeepSeek when a key is present, unless WISP_BRAIN says otherwise', () => {
  const { backendEnv } = require('../../desktop/security.cjs');
  assert.equal(backendEnv({ DEEPSEEK_API_KEY: 'k' }).WISP_BRAIN, 'deepseek');
  assert.equal(backendEnv({}).WISP_BRAIN, 'demo');
  assert.equal(backendEnv({ DEEPSEEK_API_KEY: 'k', WISP_BRAIN: 'openai' }).WISP_BRAIN, 'openai');
});

test('with a key and no explicit choice: Flash for everyday, Pro as planner', () => {
  const { backendEnv } = require('../../desktop/security.cjs');
  const e = backendEnv({ DEEPSEEK_API_KEY: 'k' });
  assert.equal(e.WISP_EXECUTOR_MODEL, 'deepseek-v4-flash');
  assert.equal(e.WISP_PLANNER_MODEL, 'deepseek-v4-pro');
  assert.equal(e.WISP_PLANNER, 'deepseek'); assert.equal(e.WISP_EXECUTOR, 'deepseek');
  const pinned = backendEnv({ DEEPSEEK_API_KEY: 'k', WISP_BRAIN: 'deepseek' });
  assert.equal(pinned.WISP_EXECUTOR, undefined);  // an explicit single brain stays single
  assert.equal(backendEnv({ DEEPSEEK_API_KEY: 'k', WISP_EXECUTOR_MODEL: 'x' }).WISP_EXECUTOR_MODEL, 'x');
});

test('the backend learns which process owns the app windows (computer control never touches them)', () => {
  const { backendEnv } = require('../../desktop/security.cjs');
  assert.equal(backendEnv({}).WISP_DESKTOP_PID, String(process.pid));
  assert.equal(backendEnv({ WISP_DESKTOP_PID: '1' }, 4242).WISP_DESKTOP_PID, '4242');  // not taken from outside
});
