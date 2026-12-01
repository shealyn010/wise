import test from 'node:test';
import assert from 'node:assert/strict';
import { defaultScope, describe, headline, scopeLabel } from '../../web/approval-text.js';

const web = { connector: 'web', method: 'fetch', target: 'https://portwatch-vi.xyz/data/tracker.json',
              purpose: 'GET https://portwatch-vi.xyz/data/tracker.json', options: ['once', 'task', 'hour', 'always'],
              task_id: 1, source: 'PortWatch VI 突破监听' };

test('local file grants name the folder scope and default to one invocation', () => {
  const a = { connector: 'files', method: 'read', options: ['once', 'hour', 'always'] };
  assert.equal(scopeLabel('hour', a), 'Allow this folder for 1 hour');
  assert.equal(scopeLabel('always', a), 'Always allow this folder');
  assert.equal(defaultScope(a), 'once');
});

test('each choice names the site it covers', () => {
  assert.equal(scopeLabel('task', web), 'Let this task reach portwatch-vi.xyz from now on');
  assert.equal(scopeLabel('always', web), 'Always allow portwatch-vi.xyz');
  assert.equal(scopeLabel('once', web), 'Allow just this once');
  assert.equal(scopeLabel('task', { connector: 'self', target: 'user.md' }), 'Allow this for this task from now on');
});

test('background tasks preselect "this task from now on"; chats preselect once', () => {
  assert.equal(defaultScope(web), 'task');
  assert.equal(defaultScope({ ...web, task_id: null, options: ['once', 'run', 'hour', 'always'] }), 'once');
  assert.equal(defaultScope({ ...web, options: ['once'] }), 'once');  // "ask once" rules stay once
});

test('mouse and keyboard steps always preselect once, even in background tasks and goals', () => {
  const cu = { connector: 'computer', method: 'key', target: 'press enter in the window “记事本”' };
  assert.equal(defaultScope({ ...cu, task_id: 3, options: ['once', 'task', 'hour'] }), 'once');
  assert.equal(defaultScope({ ...cu, goal_id: 2, options: ['once', 'goal', 'hour'] }), 'once');
  assert.equal(defaultScope({ ...cu, options: ['once', 'run', 'hour'] }), 'once');
});

test('the card says who asks and what in plain words', () => {
  assert.equal(headline(web, true), 'Your background task “PortWatch VI 突破监听” needs your OK');
  assert.equal(describe(web), 'Read the web page https://portwatch-vi.xyz/data/tracker.json');
  assert.equal(describe({ purpose: 'Save the file files/a.json' }), 'Save the file files/a.json');
});
