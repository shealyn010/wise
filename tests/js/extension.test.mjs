import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import {createWorker, loopback, needsUser, readDocument} from '../../extension/background.mjs';

function setup(data = {}) {
  const state = {connection: {base: 'http://127.0.0.1:8000', token: 'paired'}, ...data};
  const calls = [];
  const session = {inflight: data.inflight};
  const result = {url: 'https://example.com/jobs', title: 'Jobs', text: '岗位列表', links: []};
  const chrome = {
    storage: {local: {get: async keys => structuredClone(state), set: async value => Object.assign(state, structuredClone(value)),
      remove: async keys => {for (const key of [keys].flat()) delete state[key];}}},
    windows: {getAll: async options => {calls.push(['windows', options]); return [{id: 7, state: 'minimized'}];},
      update: async (...args) => calls.push(['window', ...args]),
      create: async options => {calls.push(['newWindow', options]); return {id: 8, tabs: [{id: 13, windowId: 8}]};}},
    tabs: {create: async options => {calls.push(['create', options]); return {id: 12};},
      get: async id => ({id, status: 'complete', url: result.url, windowId: 7}),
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
  assert.deepEqual(manifest.host_permissions, ['http://127.0.0.1/*']);  // only the local Wise, to pair by itself
  assert.ok(manifest.optional_host_permissions.includes('https://*/*'));
  assert.equal((fs.readFileSync(new URL('../../extension/background.mjs', import.meta.url), 'utf8').match(/windows\s*\.\s*create\s*\(/g) || []).length, 1);
  const blocked = /\.click\s*\(|\.dblclick\s*\(|\.fill\s*\(|\.type\s*\(|\.submit\s*\(|\.requestSubmit\s*\(|dispatchEvent\s*\(|document\s*\.\s*cookie|chrome\s*\.\s*(?:cookies|history|debugger|webRequest)|\.value\s*=|navigator\s*\.\s*webdriver|userAgent|\.focus\s*\(/i;
  for (const name of fs.readdirSync(new URL('../../extension/', import.meta.url)).filter(name => /\.(?:m?js|html)$/.test(name)))
    assert.equal(blocked.test(fs.readFileSync(new URL('../../extension/' + name, import.meta.url), 'utf8')), false, name);
  // Window changes only in present() (show a page that needs the user) and tuck() (minimise Wise's own browser).
  const bg = fs.readFileSync(new URL('../../extension/background.mjs', import.meta.url), 'utf8');
  const windowBlock = bg.slice(bg.indexOf('async function present('), bg.indexOf('async function bootstrap('));
  assert.equal((bg.match(/windows\s*\.\s*update\s*\(/g) || []).length, 2);
  assert.equal((windowBlock.match(/windows\s*\.\s*update\s*\(/g) || []).length, 2);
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

test('no browser window (Edge running in the background) reads in a minimised window; authorization opens extension UI only', async () => {
  const a = setup(); a.chrome.windows.getAll = async () => [];
  await a.worker.run(job);
  assert.deepEqual(a.calls.filter(c => c[0] === 'newWindow').map(c => [c[1].state, c[1].focused]), [['minimized', false]]);
  assert.ok(a.calls.some(c => c[0] === 'read') && !a.calls.some(c => c[0] === 'create'));
  const b = setup(); b.chrome.permissions.contains = async () => false;
  await b.worker.run({...job, kind: 'authorize'});
  assert.ok(b.calls.find(c => c[0] === 'create')[1].url.startsWith('chrome-extension://test/popup.html?job='));
  assert.ok(!b.calls.some(c => c[0] === 'read'));
});

test("Wise's own browser (site permission already there) opens the login page and brings the window up", async () => {
  const c = setup();
  const fetcher = async (url, options) => {
    c.calls.push(['fetch', url]);
    return {ok: true, json: async () => url.endsWith('/bridge/login') ? {id: 'auth1', url: 'https://example.com/'} : {ok: true}};
  };
  const worker = createWorker(c.chrome, fetcher, async () => {});
  await worker.run({id: 'auth1', kind: 'authorize', domain: 'example.com', url: 'https://example.com/'});
  assert.deepEqual(c.calls.find(x => x[0] === 'create')[1], {url: 'https://example.com/', active: true, windowId: 7});
  assert.deepEqual(c.calls.find(x => x[0] === 'window').slice(1), [7, {state: 'normal', focused: true}]);
  assert.ok(!c.calls.some(x => x[0] === 'read'));
  assert.ok(c.calls.some(x => x[0] === 'fetch' && x[1].endsWith('/bridge/result/auth1')));
});

test("wisp.json pairs Wise's own browser once and minimises it at start", async () => {
  const d = setup({connection: undefined});
  delete d.state.connection;
  const fetcher = async (url, options) => {
    d.calls.push(['fetch', url, options?.body]);
    if (url === 'chrome-extension://test/wisp.json')
      return {ok: true, json: async () => ({base: 'http://127.0.0.1:8000', code: 'ABC', dedicated: true})};
    if (url.endsWith('/bridge/pair')) return {ok: true, json: async () => ({token: 'tok'})};
    return {ok: true, json: async () => ({jobs: [], sites: []})};
  };
  const worker = createWorker(d.chrome, fetcher, async () => {});
  await worker.tick();
  assert.deepEqual(d.state.connection, {base: 'http://127.0.0.1:8000', token: 'tok'});
  assert.equal(JSON.parse(d.calls.find(x => String(x[1]).endsWith('/bridge/pair'))[2]).code, 'ABC');
  assert.deepEqual(d.calls.find(x => x[0] === 'window').slice(1), [7, {state: 'minimized'}]);
  assert.ok(d.calls.some(x => String(x[1]).endsWith('/bridge/poll')));
  await worker.tick();
  assert.equal(d.calls.filter(x => String(x[1]).endsWith('/bridge/pair')).length, 1);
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

test("Wise's own browser re-pairs by itself when Wise comes back on another port", async () => {
  const e = setup();  // paired with http://127.0.0.1:8000
  const fetcher = async (url, options) => {
    e.calls.push(['fetch', url, options?.body]);
    if (url === 'chrome-extension://test/wisp.json')
      return {ok: true, json: async () => ({base: 'http://127.0.0.1:9100', code: 'NEW', dedicated: true})};
    if (url.endsWith('/bridge/pair')) return {ok: true, json: async () => ({token: 'tok2'})};
    return {ok: true, json: async () => ({jobs: [], sites: []})};
  };
  const worker = createWorker(e.chrome, fetcher, async () => {});
  await worker.tick();
  assert.deepEqual(e.state.connection, {base: 'http://127.0.0.1:9100', token: 'tok2'});
  assert.ok(e.calls.some(x => x[1] === 'http://127.0.0.1:9100/bridge/pair'));
  await worker.tick();  // same address now: no second pairing
  assert.equal(e.calls.filter(x => String(x[1]).endsWith('/bridge/pair')).length, 1);
});

test("a background tab that never reports 'complete' is still read (the user's own Edge throttles them)", async () => {
  const {worker, chrome, calls, state} = setup();
  chrome.tabs.get = async id => ({id, status: 'loading', url: 'https://example.com/jobs', windowId: 7});
  await worker.run(job);
  assert.ok(calls.some(c => c[0] === 'read'));
  assert.equal(state.outbox.request.status, 'ok');
});

test('the extension reloads itself when Wise reports new code in wisp.json', async () => {
  const f = setup();
  let rev = 'r1', reloaded = 0;
  f.chrome.runtime.reload = () => { reloaded += 1; };
  const fetcher = async url => url === 'chrome-extension://test/wisp.json'
    ? {ok: true, json: async () => ({base: 'http://127.0.0.1:8000', code: 'C', rev})}
    : {ok: true, json: async () => ({jobs: [], sites: []})};
  const worker = createWorker(f.chrome, fetcher, async () => {});
  await worker.tick();
  await worker.tick();
  assert.equal(reloaded, 0);
  rev = 'r2';
  await worker.tick();
  assert.equal(reloaded, 1);
});


test("job cards that are not links are read from the page's embedded state (Zhaopin), same site only, before anchors", () => {
  const state = {positionList: [
    {name: 'AI 应用开发实习生', positionUrl: 'https://www.zhaopin.com/jobdetail/CC1J1.htm', companyUrl: 'https://www.zhaopin.com/c/1'},
    {name: '外站岗位', positionUrl: 'https://evil.example/jobdetail/2.htm'},
    {positionName: '大模型应用工程师', positionUrl: 'https://www.zhaopin.com/jobdetail/CC2J2.htm'}]};
  const scripts = [{textContent: '__INITIAL_STATE__=' + JSON.stringify(state)}, {textContent: 'console.log(1)'},
    {textContent: '__BROKEN__={'}];
  const anchors = [{href: 'https://www.zhaopin.com/', innerText: '首页'}, {href: 'https://www.zhaopin.com/jobdetail/CC2J2.htm', innerText: 'dup'},
    {href: 'javascript:;', innerText: 'x'}];
  globalThis.location = {href: 'https://www.zhaopin.com/jobs/?kw=x', hostname: 'www.zhaopin.com'};
  globalThis.document = {title: '智联', body: {innerText: '岗位'},
    querySelectorAll: selector => selector.startsWith('script') ? scripts : selector === 'a[href]' ? anchors : []};
  try {
    assert.deepEqual(readDocument().links.map(l => [l.text, l.url]), [
      ['AI 应用开发实习生', 'https://www.zhaopin.com/jobdetail/CC1J1.htm'],
      ['大模型应用工程师', 'https://www.zhaopin.com/jobdetail/CC2J2.htm'],
      ['首页', 'https://www.zhaopin.com/']]);
  } finally { delete globalThis.document; delete globalThis.location; }
});
