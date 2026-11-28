const test = require('node:test');
const assert = require('node:assert');
const { local, external, frameAllowed } = require('../../desktop/security.cjs');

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
