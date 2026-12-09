import {createWorker, loopback, pattern} from './background.mjs';
const worker = createWorker(chrome);
const status = document.getElementById('status');
const show = err => {status.textContent = String(err.message || err);};
document.getElementById('pair').onclick = () => {
  let base;
  try {base = loopback(document.getElementById('base').value);} catch (err) {show(err); return;}
  // Request from the gesture before any asynchronous work. Website permissions are separate.
  chrome.permissions.request({origins: ['http://127.0.0.1/*']}).then(async granted => {
    if (!granted) throw new Error('需要本机 Wisp 连接权限');
    const response = await fetch(base + '/bridge/pair', {method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({code: document.getElementById('code').value}), redirect: 'error', credentials: 'omit', signal: AbortSignal.timeout(10000)});
    const data = await response.json(); if (!response.ok) throw new Error(data.detail);
    await chrome.storage.local.set({connection: {base, token: data.token}, sites: [], outbox: {}, closed: []});
    await chrome.storage.session.set({waiting: {}});
    status.textContent = '已配对。在 Wisp 添加网站后，回到这里逐个授权。';
    await chrome.runtime.sendMessage('wake');
    await refresh();
  }).catch(show);
};
document.getElementById('disconnect').onclick = async () => {
  await chrome.storage.local.remove('connection');
  status.textContent = '本地配对已清除；请在 Wisp 连接页解除配对以撤销令牌。';
};
async function refresh() {
  const {connection, sites = []} = await chrome.storage.local.get(['connection', 'sites']);
  if (!connection) return;
  document.getElementById('pairing').hidden = true;
  const id = new URL(location.href).searchParams.get('job');
  const job = id ? (await chrome.storage.local.get('authorize_' + id))['authorize_' + id] : null;
  const domains = job ? [job.domain] : sites;
  const list = document.getElementById('sites'); list.replaceChildren();
  for (const domain of domains) {
    const button = document.createElement('button');
    button.textContent = '授权 ' + domain + ' 并打开登录页';
    button.onclick = () => {
      chrome.permissions.request({origins: [pattern(domain)]}).then(async granted => {
        if (!granted) throw new Error('你未授权此网站，Wisp 不会使用扩展读取它');
        // Confirm the site is still user-added and this authorization job is still current before opening it.
        const data = await worker.api('sites');
        if (!data.sites.includes(domain) || (job && !data.jobs.includes(job.id))) throw new Error('网站或授权请求已失效，请回到 Wisp 重新打开');
        // The worker owns opening and registering the tab: a toolbar popup closes on tab activation.
        const response = await chrome.runtime.sendMessage({kind: 'open-login', domain, id: job?.id});
        if (response?.error) throw new Error(response.error);
        status.textContent = '已授权。请自行登录或验证，完成后关闭刚打开的标签页，Wisp 会自动继续。';
        await chrome.runtime.sendMessage('wake');
      }).catch(show);
    };
    list.append(button);
  }
}
refresh().catch(show);
