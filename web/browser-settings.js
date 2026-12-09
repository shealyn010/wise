import { t } from './i18n.js';

export async function browserSettings(container) {
  const section = document.createElement('section'); section.className = 'settings-section';
  section.innerHTML = `<h2>Background browser</h2>
    <p>Read pages that need JavaScript or your login. Wisp requests only sites you add and authorize. Your browser loads page resources normally. No clicks, typing, applications or HR messages. Log in and handle verification yourself.</p>
    <p>At least 15 seconds between pages on each site; 60 pages per day by default. Close all Wisp Chrome windows after login to resume automatically.</p>
    <p>Install Wisp: open chrome://extensions or edge://extensions, enable Developer mode, choose Load unpacked, and select this project's extension folder.</p>
    <p data-extension-state></p><div class="row" data-extension-actions></div><p data-extension-code></p>
    <form data-browser-form class="server-form"><input name="domain" required placeholder="Domain, e.g. zhipin.com" aria-label="Domain, e.g. zhipin.com">
      <input name="daily_pages" type="number" min="1" max="10000" value="60" aria-label="Daily page limit">
      <button>Add website</button></form>
    <p role="status" data-browser-status></p><ul class="mute-list" data-browser-list></ul>`;
  container.append(section);
  const status = section.querySelector('[data-browser-status]');
  const api = async (method, path = '', body) => {
    const response = await fetch('/api/browser/sites' + path, { method,
      headers: { 'X-Wisp': '1', 'Content-Type': 'application/json' }, body: body ? JSON.stringify(body) : undefined });
    const data = await response.json(); if (!response.ok) throw new Error(data.detail); return data;
  };
  const button = (label, fn, disabled = false) => {
    const b = document.createElement('button'); b.type = 'button'; b.textContent = t(label); b.disabled = disabled;
    b.onclick = async () => {
      b.disabled = true; status.textContent = '';
      try { await fn(); await refresh(); } catch (err) { status.textContent = t(err.message); }
      finally { if (b.isConnected) b.disabled = disabled; }
    };
    return b;
  };
  let generation = 0, timer;
  const extensionAPI = async action => {
    const response = await fetch('/api/browser/extension/' + action, {method: 'POST', headers: {'X-Wisp': '1'}});
    const data = await response.json(); if (!response.ok) throw new Error(data.detail); return data;
  };
  section.querySelector('[data-extension-actions]').append(
    button('Generate pairing code', async () => {
      const data = await extensionAPI('code');
      section.querySelector('[data-extension-code]').textContent = `${t('Enter this code in the Wisp extension (valid for 5 minutes)')}: ${data.code} · ${location.origin.replace('localhost', '127.0.0.1')}`;
    }), button('Unpair extension', async () => {
      await extensionAPI('unpair'); section.querySelector('[data-extension-code]').textContent = '';
    }));
  const refresh = async () => {
    const current = ++generation; clearTimeout(timer);
    const data = await api('GET');
    if (!section.isConnected || current !== generation) return;
    const list = section.querySelector('[data-browser-list]');
    if (list.contains(document.activeElement) && document.activeElement.tagName === 'INPUT') {
      timer = setTimeout(() => { if (section.isConnected) refresh().catch(err => {status.textContent = t(err.message);}); }, 5000);
      return;
    }
    list.replaceChildren();
    section.querySelector('[data-extension-state]').textContent = t('Wisp extension') + ': ' + t({online: 'Extension online', offline: 'Extension offline', unpaired: 'Extension not installed / not paired'}[data.extension?.state || 'unpaired']);
    if (data.error) status.textContent = t(data.error);
    if (!data.sites.length) { const li = document.createElement('li'); li.textContent = t('No browser sites yet.'); list.append(li); }
    for (const site of data.sites) {
      const li = document.createElement('li'), info = document.createElement('span'), name = document.createElement('b');
      name.dataset.noI18n = ''; name.textContent = site.domain + ' · ';
      const state = document.createElement('span');
      state.textContent = t({ ok: 'Browser ready', needs_user: 'Needs your attention', paused: 'Browser paused' }[site.state]);
      const count = document.createElement('span'); count.dataset.noI18n = '';
      count.textContent = ` · ${t('Pages read today')}: ${site.pages_today} / ${site.daily_pages}`;
      count.textContent += ' · ' + t(data.extension?.authorized.includes(site.domain) ? 'Browser permission granted' : 'Browser permission not granted');
      info.append(name, state, count);
      if (site.state_reason) { const reason = document.createElement('div'); reason.textContent = site.state_reason; info.append(reason); }
      const limit = document.createElement('input'); limit.type = 'number'; limit.min = '1'; limit.max = '10000';
      limit.value = site.daily_pages; limit.setAttribute('aria-label', t('Daily page limit')); limit.style.width = '80px';
      li.append(info, button(data.extension?.online ? 'Authorize in your browser / log in' : 'Open window to log in / verify', async () => {
        const result = await api('POST', `/${site.id}/window`); status.textContent = t(result.extension ? 'Confirm the website permission in the extension tab, log in yourself, then close the login tab to continue.' : 'Log in yourself, then close all Wisp Chrome windows. I will continue automatically.');
      }, (!data.extension?.online && !!data.error) || data.window_open),
      button('Handled', () => api('POST', `/${site.id}/handled`), data.window_open),
      button(site.state === 'paused' ? 'Resume' : 'Pause', () => api('PATCH', `/${site.id}`, { paused: site.state !== 'paused' })),
      limit, button('Save page limit', () => api('PATCH', `/${site.id}`, { daily_pages: Number(limit.value) })),
      button('Remove', () => api('DELETE', `/${site.id}`), data.window_open));
      list.append(li);
    }
    // Closing Chrome can return focus before the backend observes the closed window.
    // Poll only while the user has a login window open; stop when this section is removed.
    timer = setTimeout(() => {
      if (section.isConnected) refresh().catch(err => { status.textContent = t(err.message); });
    }, data.window_open ? 750 : 5000);
  };
  section.querySelector('[data-browser-form]').onsubmit = async e => {
    e.preventDefault(); const form = e.target, b = form.querySelector('button'); b.disabled = true;
    try {
      const site = await api('POST', '', { domain: form.elements.domain.value.trim(), daily_pages: Number(form.elements.daily_pages.value) });
      if ((await api('GET')).extension?.online) await api('POST', `/${site.id}/window`);
      form.reset(); await refresh(); status.textContent = t('Website added.');
    } catch (err) { status.textContent = t(err.message); } finally { b.disabled = false; }
  };
  // Refresh on return from Chrome, without retaining timers after navigating away.
  window.addEventListener('focus', function onFocus() {
    if (!section.isConnected) { window.removeEventListener('focus', onFocus); return; }
    refresh().catch(err => { status.textContent = t(err.message); });
  });
  await refresh();
}
