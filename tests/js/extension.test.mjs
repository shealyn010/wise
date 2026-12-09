import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import {createWorker, loopback, needsUser} from '../../extension/background.mjs';

function setup(data = {}) {
  const state = {connection: {base: 'http://127.0.0.1:8000', token: 'paired'}, ...data};
  const calls = [];
  const session = {inflight: data.inflight};
  const result = {url: 'https://example.com/jobs', title: 'Jobs', text: '岗位列表', links: []};
  const chrome = {
    storage: {local: {get: async keys => structuredClone(state), set: async value => Object.assign(state, structuredClone(value)),
      remove: async keys => {for (const key of [keys].flat()) delete state[key];}}},
    windows: {getAll: async options => {calls.push(['windows', options]); return [{id: 7, state: 'minimized'}];}},
    tabs: {create: async options => {calls.push(['create', options]); return {id: 12};},
      get: async id => ({id, status: 'complete', url: result.url}),
      update: async (...args) => calls.push(['update', ...args]), remove: async id => calls.push(['remove', id])},
    permissions: {contains: async () => true},
    scripting: {executeScript: async options => {calls.push(['read', options.target]); return [{result: structuredClone(result)}];}},
    runtime: {getURL: path => 'chrome-extension://test/' + path},
  };
  chrome.storage.session = {get: async () => structuredClone(session), set: async value => Object.assign(session, structuredClone(value)),
    remove: async keys => {for (const key of [keys].flat()) delete session[key];}};
  const fetcher = async (url, options) => {calls.push(['fetch', url, JSON.parse(options.body), options]); return {ok: true, json: async () => ({jobs: [], sites: ['example.com']})};};
  return {state, session, calls, result, chrome, worker: createWorker(chrome, fetcher, async () => {})};
}
const job = {id: 'request', kind: 'read', domain: 'example.com', url: 'https://example.com/jobs'};

test('extension source has no page mutation, secret or history APIs', () => {
  const manifest = JSON.parse(fs.readFileSync(new URL('../../extension/manifest.json', import.meta.url)));
  assert.deepEqual(manifest.permissions, ['tabs', 'scripting', 'storage', 'alarms']);
  assert.equal(manifest.host_permissions, undefined);
  assert.ok(manifest.optional_host_permissions.includes('https://*/*'));
  const blocked = /\.click\s*\(|\.dblclick\s*\(|\.fill\s*\(|\.type\s*\(|\.submit\s*\(|\.requestSubmit\s*\(|dispatchEvent\s*\(|document\s*\.\s*cookie|chrome\s*\.\s*(?:cookies|history|debugger|webRequest)|\.value\s*=|navigator\s*\.\s*webdriver|userAgent|\.focus\s*\(|windows\s*\.\s*(?:create|update)\s*\(/i;
  for (const name of fs.readdirSync(new URL('../../extension/', import.meta.url)).filter(name => /\.(?:m?js|html)$/.test(name)))
    assert.equal(blocked.test(fs.readFileSync(new URL('../../extension/' + name, import.meta.url), 'utf8')), false, name);
  const pageActions = /\.click\s*\(|\.submit\s*\(|dispatchEvent\s*\(|document\s*\.\s*cookie|chrome\s*\.\s*(?:cookies|history|debugger)|\.executeScript\s*\(/;
  assert.equal(pageActions.test(fs.readFileSync(new URL('../../extension/popup.mjs', import.meta.url), 'utf8')), false);
});

test('transport accepts only literal loopback, rejects credentials, redirects and paths', () => {
  assert.equal(loopback('http://127.0.0.1:8000'), 'http://127.0.0.1:8000');
  for (const value of ['https://127.0.0.1', 'http://localhost', 'http://example.com', 'http://127.0.0.1.evil', 'http://u:p@127.0.0.1', 'http://127.0.0.1/x'])
    assert.throws(() => loopback(value));
});

test('read opens an inactive tab in existing minimized window, reads and closes only that tab', async () => {
  const {worker, calls, state} = setup();
  await worker.run(job);
  assert.deepEqual(calls.find(c => c[0] === 'create')[1], {url: job.url, active: false, windowId: 7});
  assert.deepEqual(calls.find(c => c[0] === 'read')[1], {tabId: 12});
  assert.deepEqual(calls.find(c => c[0] === 'remove'), ['remove', 12]);
  assert.equal(state.outbox.request.status, 'ok');
  await worker.flush();
  const request = calls.find(c => c[0] === 'fetch');
  assert.equal(request[3].credentials, 'omit');
  assert.equal(request[3].redirect, 'error');
  assert.equal(request[3].headers.Authorization, 'Bearer paired');
});

test('verification and login stay open for the user; close notifies Wisp after the result', async () => {
  const {worker, result, calls, state} = setup();
  result.text = 'Security Verification';
  await worker.run(job);
  assert.equal(state.outbox.request.status, 'needs_user');
  assert.ok(calls.some(c => c[0] === 'update' && c[2].active));
  assert.ok(!calls.some(c => c[0] === 'remove'));
  await worker.onRemoved(12);
  assert.deepEqual(calls.filter(c => c[0] === 'fetch').map(c => c[1].split('/bridge/')[1]), ['result/request', 'closed/request']);
  await worker.onRemoved(1234);
  assert.equal(calls.filter(c => c[0] === 'fetch').length, 2);
  assert.ok(needsUser({url: 'https://example.com/login', text: ''}));
});

test('permission revoked, cross-site redirects and unknown jobs never inspect a page', async () => {
  const a = setup(); a.chrome.permissions.contains = async () => false;
  await assert.rejects(a.worker.run(job));
  assert.ok(!a.calls.some(c => c[0] === 'create'));
  const b = setup(); b.result.url = 'https://evil.example/';
  await assert.rejects(b.worker.run(job));
  assert.ok(!b.calls.some(c => c[0] === 'read'));
  assert.ok(b.calls.some(c => c[0] === 'remove'));
  await assert.rejects(b.worker.run({...job, kind: 'send'}));
});

test('no browser window means no new window or tab; user authorization opens extension UI only', async () => {
  const a = setup(); a.chrome.windows.getAll = async () => [];
  await assert.rejects(a.worker.run(job));
  assert.ok(!a.calls.some(c => c[0] === 'create'));
  const b = setup();
  await b.worker.run({...job, kind: 'authorize'});
  assert.ok(b.calls.find(c => c[0] === 'create')[1].url.startsWith('chrome-extension://test/popup.html?job='));
  assert.ok(!b.calls.some(c => c[0] === 'read'));
});

test('worker restart reports an interrupted read and closes its owned tab without reopening', async () => {
  const {worker, calls} = setup({inflight: {id: 'old', tabId: 19}});
  await worker.tick();
  assert.ok(calls.some(c => c[0] === 'remove' && c[1] === 19));
  assert.ok(!calls.some(c => c[0] === 'create'));
  assert.ok(calls.find(c => c[0] === 'fetch' && c[1].endsWith('/result/old')));
});

test('browser restart clears tab ownership; stale local tab IDs never close unrelated tabs', async () => {
  const {worker, calls, session} = setup({inflight: {id: 'old', tabId: 19}, waiting: {12: 'old-login'}});
  delete session.inflight;
  await worker.tick();
  await worker.onRemoved(12);
  assert.ok(!calls.some(c => c[0] === 'remove'));
  assert.ok(!calls.some(c => c[0] === 'fetch' && c[1].includes('/closed/')));
});

test('simultaneous close events serialize delivery and retain every ticket', async () => {
  const {worker, calls, session} = setup();
  session.waiting = {12: 'first', 13: 'second'};
  await Promise.all([worker.onRemoved(12), worker.onRemoved(13)]);
  const sent = calls.filter(c => c[0] === 'fetch' && c[1].includes('/closed/')).map(c => c[1].split('/').at(-1));
  assert.ok(sent.includes('first') && sent.includes('second'));
  assert.deepEqual(session.waiting, {});
});

test('an immediate user close after activation delivers needs_user before the close ticket', async () => {
  const {worker, result, chrome, calls} = setup();
  result.text = '请先登录';
  chrome.tabs.update = async id => worker.onRemoved(id);
  await worker.run(job);
  assert.deepEqual(calls.filter(c => c[0] === 'fetch').map(c => c[1].split('/bridge/')[1]), ['result/request', 'closed/request']);
});

test('worker opens and registers login itself even when the toolbar popup disappears', async () => {
  const {chrome, session, calls} = setup();
  const worker = createWorker(chrome, async (url, options) => {
    calls.push(['bridge', url, JSON.parse(options.body)]);
    return {ok: true, json: async () => url.endsWith('/login') ? {id: 'login-job', url: 'https://example.com/'} : {ok: true}};
  });
  await worker.openLogin('example.com', 'login-job');
  assert.ok(calls.some(c => c[0] === 'create' && c[1].active));
  assert.equal(session.waiting[12], 'login-job');
  assert.ok(calls.some(c => c[0] === 'bridge' && c[1].endsWith('/result/login-job') && c[2].status === 'needs_user'));
  const popup = fs.readFileSync(new URL('../../extension/popup.mjs', import.meta.url), 'utf8');
  assert.ok(popup.includes("kind: 'open-login'"));
  assert.ok(!popup.includes('worker.newTab'));
});
