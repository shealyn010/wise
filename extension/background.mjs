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
  return {title: document.title.slice(0, 500), url: location.href, text: (document.body?.innerText || '').slice(0, 48000),
    verification, links: [...document.querySelectorAll('a[href]')].slice(0, 150).map(a => ({text: a.innerText.slice(0, 300), url: a.href.slice(0, 4000)}))};
}

export function needsUser(data) {
  const path = new URL(data.url).pathname;
  return data.verification || /\/(?:web\/user|login|signin|passport|captcha|challenge|security-check)(?:[/.]|$)/i.test(path)
    || /安全验证|请完成验证|登录后查看|请先登录|扫码登录后|拖动滑块|访问异常|人机验证|security verification|verify you are human/i.test(data.text);
}

export function createWorker(chrome, fetcher = fetch, sleep = ms => new Promise(resolve => setTimeout(resolve, ms))) {
  let polling = false;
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
    if (!windows.length) throw new Error('请先打开一个浏览器窗口');
    const win = windows.find(w => w.focused) || windows[0];
    return chrome.tabs.create({url, active, windowId: win.id});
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
      await chrome.storage.local.set({['authorize_' + job.id]: job});
      await newTab(chrome.runtime.getURL('popup.html') + '?job=' + encodeURIComponent(job.id), true);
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
      const end = Date.now() + 15000;
      while (true) {
        const current = await chrome.tabs.get(tab.id);
        if (current.url && !allowed(current.url, job.domain)) throw stop('跳转到未授权的网站，已停止读取');
        if (current.status === 'complete') break;
        if (Date.now() >= end) throw new Error('网页加载超时');
        await sleep(250);
      }
      await sleep(1500);
      const current = await chrome.tabs.get(tab.id);
      if (!allowed(current.url, job.domain)) throw stop('跳转到未授权的网站，已停止读取');
      const [{result}] = await chrome.scripting.executeScript({target: {tabId: tab.id}, func: readDocument});
      if (!allowed(result.url, job.domain)) throw stop('读取期间跳转到未授权的网站');
      if (needsUser(result)) {
        retain = true;
        await hold(tab.id, job.id, {...result, status: 'needs_user'});
        await chrome.tabs.update(tab.id, {active: true});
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
    try {tab = await newTab(login.url, true);}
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
