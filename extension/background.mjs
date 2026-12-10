// Only Wisp-created tabs are inspected. No page-supplied code or action is accepted.
export function loopback(value) {
  const u = new URL(value);
  if (u.protocol !== 'http:' || u.hostname !== '127.0.0.1' || u.username || u.password || u.pathname !== '/' || u.search || u.hash)
    throw new Error('请使用 http://127.0.0.1:端口');
  return u.origin;
}

export function pattern(domain) {
  if (!/^[a-z0-9]+(?:[a-z0-9.-]*[a-z0-9])?$/.test(domain) || domain.includes('..')) throw new Error('网站域名无效');
  return `https://*.${domain}/*`;
}

export function allowed(url, domain) {
  const u = new URL(url);
  return u.protocol === 'https:' && !u.username && !u.password && (u.hostname === domain || u.hostname.endsWith('.' + domain));
}

function stop(message) { return Object.assign(new Error(message), {denied: true}); }

// This fixed function is the entire page-side capability. It reads rendered text, never form values.
export function readDocument() {
  const selectors = '.nc-container, .nc_wrapper, [class*="geetest"], [id*="captcha"], [class*="captcha"], [class*="slider-verify"]';
  const verification = [...document.querySelectorAll(selectors)].some(el => el.getClientRects().length > 0);
  // Job cards that are not links (Zhaopin's open a job by script; found 2026-12-09) still carry their title and
  // detail URL in the page's embedded state, e.g. <script>__INITIAL_STATE__={...}</script>. Read it, never run it.
  const embedded = [];
  const site = location.hostname.split('.').slice(-2).join('.');
  for (const script of document.querySelectorAll('script:not([src])')) {
    const head = /^\s*(?:window\.)?__[A-Z_]+__\s*=\s*/.exec(script.textContent || '');
    if (!head) continue;
    let state;
    try { state = JSON.parse(script.textContent.slice(head[0].length).trim().replace(/;$/, '')); } catch { continue; }
    const queue = [state];
    for (let i = 0; i < queue.length && i < 200000 && embedded.length < 200; i++) {
      const item = queue[i];
      if (!item || typeof item !== 'object') continue;
      if (!Array.isArray(item)) {
        const name = ['positionName', 'jobName', 'name', 'title'].map(k => item[k]).find(v => typeof v === 'string' && v.trim());
        const url = ['positionUrl', 'jobUrl', 'detailUrl'].map(k => item[k]).find(v => typeof v === 'string' && /^https?:\/\//.test(v));
        let host = '';
        try { host = url ? new URL(url).hostname : ''; } catch {}
        if (name && host && (host === site || host.endsWith('.' + site))) embedded.push({text: name.slice(0, 300), url: url.slice(0, 4000)});
      }
      for (const value of Object.values(item)) if (value && typeof value === 'object') queue.push(value);
    }
  }
  const seen = new Set();
  const anchors = [...document.querySelectorAll('a[href]')].filter(a => /^https?:/.test(a.href))
    .map(a => ({text: a.innerText.slice(0, 300), url: a.href.slice(0, 4000)}));
  return {title: document.title.slice(0, 500), url: location.href, text: (document.body?.innerText || '').slice(0, 48000),
    // Real links only, each once, before the cap: Boss's filter menus hold hundreds of "javascript:;" anchors that
    // used to fill the first 150 and push every job card out. Embedded job links come first for the same reason.
    verification, links: [...embedded, ...anchors].filter(l => !seen.has(l.url) && seen.add(l.url)).slice(0, 300)};
}

export function needsUser(data) {
  const path = new URL(data.url).pathname;
  return data.verification || /\/(?:web\/user|login|signin|passport|captcha|challenge|security-check)(?:[/.]|$)/i.test(path)
    || /安全验证|请完成验证|登录后查看|请先登录|扫码登录后|拖动滑块|访问异常|人机验证|验证连接安全性|security verification|verify you are human|protected by tencent cloud edgeone/i.test(data.text + ' ' + (data.title || ''));
}

export function createWorker(chrome, fetcher = fetch, sleep = ms => new Promise(resolve => setTimeout(resolve, ms))) {
  let polling = false;
  let booted = false;
  let rev = null;  // the code revision this worker started with
  let operations = Promise.resolve();
  const serial = fn => {
    const task = operations.then(fn, fn);
    operations = task.catch(() => {});
    return task;
  };
  async function api(path, data = {}) {
    const {connection} = await chrome.storage.local.get('connection');
    if (!connection) throw new Error('请先配对');
    const response = await fetcher(loopback(connection.base) + '/bridge/' + path, {method: 'POST',
      headers: {'Content-Type': 'application/json', Authorization: 'Bearer ' + connection.token}, body: JSON.stringify(data),
      signal: AbortSignal.timeout(24000), redirect: 'error', credentials: 'omit'});
    if (!response.ok) {
      if (response.status === 401) await chrome.storage.local.remove('connection');
      throw new Error(`Wisp ${response.status}`);
    }
    return response.json();
  }
  async function newTab(url, active = false) {
    // Existing window only: tabs.create without a window can otherwise open a new window.
    const windows = await chrome.windows.getAll({windowTypes: ['normal']});
    if (!windows.length) {
      // Edge keeps running without a window after the user closes it (startup boost), and so does this
      // extension. Read in a minimised window rather than fail (found 2026-12-09: "请先打开一个浏览器窗口").
      const created = await chrome.windows.create({url, focused: active, state: active ? 'normal' : 'minimized'});
      return created.tabs[0];
    }
    const win = windows.find(w => w.focused) || windows[0];
    return chrome.tabs.create({url, active, windowId: win.id});
  }
  // The only two window changes: bring the window up when a page needs the user (login / verification),
  // and keep Wise's own dedicated browser minimised otherwise. Never a new window, never page input.
  async function present(tabId) {
    await chrome.tabs.update(tabId, {active: true});
    const tab = await chrome.tabs.get(tabId).catch(() => null);
    if (tab?.windowId !== undefined) await chrome.windows.update(tab.windowId, {state: 'normal', focused: true}).catch(() => {});
  }
  async function tuck() {
    for (const w of await chrome.windows.getAll({windowTypes: ['normal']}))
      await chrome.windows.update(w.id, {state: 'minimized'}).catch(() => {});
  }
  // Wise's dedicated Edge: Wise writes wisp.json (local address, one-time code) into the extension folder it
  // launched with. Only something that can already write to this machine can put a code there.
  async function bootstrap() {
    let local;
    try {
      const response = await fetcher(chrome.runtime.getURL('wisp.json'));
      if (!response.ok) return null;
      local = await response.json();
    } catch { return null; }
    // Wise writes the current code revision; a different one means this folder was updated: reload from disk.
    if (local.rev) {
      if (rev === null) rev = local.rev;
      else if (rev !== local.rev && chrome.runtime.reload) { chrome.runtime.reload(); return null; }
    }
    const {connection, tried} = await chrome.storage.local.get(['connection', 'tried']);
    // Re-pair when Wise moved to another port (its saved port was taken): the old address would never answer.
    // Each code is tried once: Wise writes a fresh one every few minutes, and failed tries count against a limit.
    if ((!connection || connection.base !== local.base) && local.code && local.code !== tried) {
      await chrome.storage.local.set({tried: local.code});
      const base = loopback(local.base);
      const response = await fetcher(base + '/bridge/pair', {method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({code: local.code}), redirect: 'error', credentials: 'omit', signal: AbortSignal.timeout(10000)});
      if (response.ok) {
        const data = await response.json();
        await chrome.storage.local.set({connection: {base, token: data.token}, sites: [], outbox: {}, closed: []});
        await chrome.storage.session.set({waiting: {}});
      }
    }
    return local;
  }
  async function hold(tabId, id, result) {
    return serial(async () => {
      const {waiting = {}} = await chrome.storage.session.get('waiting');
      const {outbox = {}} = await chrome.storage.local.get('outbox');
      waiting[tabId] = id;
      outbox[id] = result;
      await chrome.storage.local.set({outbox});
      await chrome.storage.session.set({waiting});
    });
  }
  async function queueResult(id, data) {
    return serial(async () => {
      const {outbox = {}} = await chrome.storage.local.get('outbox');
      outbox[id] = data;
      await chrome.storage.local.set({outbox});
    });
  }
  async function flush() {
    return serial(async () => {
      const {outbox = {}} = await chrome.storage.local.get('outbox');
      for (const [id, result] of Object.entries(outbox)) {
        try { await api('result/' + id, result); }
        catch (err) { if (!String(err).includes('404')) throw err; }
        delete outbox[id];
        await chrome.storage.local.set({outbox});
      }
      const {closed = []} = await chrome.storage.local.get('closed');
      for (const id of closed) await api('closed/' + id);
      await chrome.storage.local.set({closed: []});
    });
  }
  async function run(job) {
    if (job.kind === 'authorize') {
      if (await chrome.permissions.contains({origins: [pattern(job.domain)]})) return openLogin(job.domain, job.id);
      await chrome.storage.local.set({['authorize_' + job.id]: job});
      const tab = await newTab(chrome.runtime.getURL('popup.html') + '?job=' + encodeURIComponent(job.id), true);
      await present(tab.id);
      return;
    }
    if (job.kind !== 'read' || !allowed(job.url, job.domain)) throw new Error('只接受指定网站的只读任务');
    if (!await chrome.permissions.contains({origins: [pattern(job.domain)]})) throw new Error('网站尚未授权');
    let tab;
    let retain = false;
    try {
      tab = await newTab(job.url);
      // Persist the task before inspecting: a worker restart never causes an automatic second page load.
      await chrome.storage.session.set({inflight: {id: job.id, tabId: tab.id}});
      // Wait for the load, but don't insist on it: in the user's own Edge a background tab may never report
      // "complete" (tab throttling, pages that keep loading). Whatever has rendered is read below.
      const end = Date.now() + 12000;
      let status = '';
      while (true) {
        const current = await chrome.tabs.get(tab.id);
        if (current.url && !allowed(current.url, job.domain)) throw stop('跳转到未授权的网站，已停止读取');
        status = current.status;
        if (status === 'complete' || Date.now() >= end) break;
        await sleep(250);
      }
      // Job lists arrive by script after the page (and after Boss's security-check reload): read again until the
      // text and links stop changing for two seconds, at most ~11 s. Reading only; nothing on the page is touched.
      let result, last = '', same = 0;
      for (let i = 0; i < 10; i++) {
        await sleep(i ? 1000 : 1500);
        const current = await chrome.tabs.get(tab.id);
        if (!allowed(current.url, job.domain)) throw stop('跳转到未授权的网站，已停止读取');
        if (!current.url) continue;  // nothing committed yet
        try {
          [{result}] = await chrome.scripting.executeScript({target: {tabId: tab.id}, func: readDocument});
        } catch (err) { status = String(err.message || err); continue; }
        if (needsUser(result)) break;
        const size = result.text.length + ':' + result.links.length;
        same = size === last ? same + 1 : 0;
        last = size;
        if (same >= 2) break;  // unchanged over two more seconds
      }
      if (!result) throw new Error('网页加载超时（' + status + '）');
      if (!allowed(result.url, job.domain)) throw stop('读取期间跳转到未授权的网站');
      if (needsUser(result)) {
        retain = true;
        await hold(tab.id, job.id, {...result, status: 'needs_user'});
        await present(tab.id);
      } else await queueResult(job.id, {...result, status: 'ok'});
    } finally {
      if (tab && !retain) await chrome.tabs.remove(tab.id).catch(() => {});
      await chrome.storage.session.remove('inflight');
    }
  }
  async function onRemoved(tabId) {
    const found = await serial(async () => {
      const {waiting = {}} = await chrome.storage.session.get('waiting');
      const {closed = []} = await chrome.storage.local.get('closed');
      if (!waiting[tabId]) return false;
      closed.push(waiting[tabId]); delete waiting[tabId];
      await chrome.storage.session.set({waiting});
      await chrome.storage.local.set({closed});
      return true;
    });
    if (!found) return;
    // Flush results first, so a quick manual close cannot race the needs_user report.
    await flush().catch(() => {});
  }
  async function tick() {
    if (polling) return;
    polling = true;
    try {
      if (!booted) {
        booted = true;
        const local = await bootstrap();
        if (local?.dedicated) await tuck();
      } else await bootstrap();  // a local file read each tick: picks up a new address or code from Wise
      const {connection, sites = []} = await chrome.storage.local.get(['connection', 'sites']);
      const {inflight} = await chrome.storage.session.get('inflight');
      if (!connection) return;
      if (inflight) {
        await chrome.tabs.remove(inflight.tabId).catch(() => {});
        await queueResult(inflight.id, {status: 'error', error: '扩展重启，请重试'});
        await chrome.storage.session.remove('inflight');
      }
      await flush();
      const granted = [];
      for (const domain of sites) if (await chrome.permissions.contains({origins: [pattern(domain)]})) granted.push(domain);
      const data = await api('poll', {granted});
      await chrome.storage.local.set({sites: data.sites});
      for (const job of data.jobs) {
        try { await run(job); }
        catch (err) { await queueResult(job.id, {status: err.denied ? 'denied' : 'error', error: String(err)}); }
      }
      await flush();
    } finally { polling = false; }
  }
  async function loginOpened(id, tabId) {
    await hold(tabId, id, {status: 'needs_user'});
    await flush();
    try {await chrome.tabs.get(tabId);} catch {await onRemoved(tabId);}
  }
  async function openLogin(domain, id) {
    if (!await chrome.permissions.contains({origins: [pattern(domain)]})) throw new Error('请先授权此网站');
    const login = await api('login', {domain, id});
    if (!allowed(login.url, domain)) throw stop('登录目标不在原网站内');
    let tab;
    try {tab = await newTab(login.url, true); await present(tab.id);}
    catch (err) {await api('result/' + login.id, {status: 'error'}); throw err;}
    await loginOpened(login.id, tab.id);
    if (id) await chrome.storage.local.remove('authorize_' + id);
  }
  return {api, run, tick, onRemoved, newTab, queueResult, flush, openLogin};
}

if (globalThis.chrome?.runtime?.id && typeof document === 'undefined') {
  const worker = createWorker(chrome);
  const tick = () => worker.tick().catch(() => {});
  // Long polls keep the worker responsive while running; alarms restart it after browser suspension.
  chrome.alarms.create('wisp-poll', {periodInMinutes: 0.5});
  chrome.alarms.onAlarm.addListener(tick);
  chrome.runtime.onStartup.addListener(tick);
  chrome.runtime.onInstalled.addListener(tick);
  chrome.tabs.onRemoved.addListener(id => worker.onRemoved(id).catch(() => {}));
  chrome.runtime.onMessage.addListener((message, sender, reply) => {
    if (sender.id !== chrome.runtime.id || sender.url?.split('?')[0] !== chrome.runtime.getURL('popup.html')) return;
    if (message === 'wake') { tick(); reply({ok: true}); }
    if (message?.kind === 'open-login') {
      worker.openLogin(message.domain, message.id).then(() => reply({ok: true}), err => reply({error: String(err)}));
      return true;
    }
  });
  setInterval(tick, 2000);
  tick();
}
