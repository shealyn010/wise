import { t } from './i18n.js';

export async function browserSettings(container) {
  const section = document.createElement('section'); section.className = 'settings-section';
  section.innerHTML = `<h2>Background browser</h2>
    <p>Read pages that need JavaScript or your login. Only sites you add here are allowed, including their resources. No clicks, typing, applications or HR messages. Log in and handle verification yourself in the visible window.</p>
    <p>At least 15 seconds between pages on each site; 60 pages per day by default. Close all Wisp Chrome windows after login to resume automatically.</p>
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
  const refresh = async () => {
    const current = ++generation; clearTimeout(timer);
    const data = await api('GET');
    if (!section.isConnected || current !== generation) return;
    const list = section.querySelector('[data-browser-list]'); list.replaceChildren();
    if (data.error) status.textContent = t(data.error);
    if (!data.sites.length) { const li = document.createElement('li'); li.textContent = t('No browser sites yet.'); list.append(li); }
    for (const site of data.sites) {
      const li = document.createElement('li'), info = document.createElement('span'), name = document.createElement('b');
      name.dataset.noI18n = ''; name.textContent = site.domain + ' · ';
      const state = document.createElement('span');
      state.textContent = t({ ok: 'Browser ready', needs_user: 'Needs your attention', paused: 'Browser paused' }[site.state]);
      const count = document.createElement('span'); count.dataset.noI18n = '';
      count.textContent = ` · ${t('Pages read today')}: ${site.pages_today} / ${site.daily_pages}`;
      info.append(name, state, count);
      if (site.state_reason) { const reason = document.createElement('div'); reason.textContent = site.state_reason; info.append(reason); }
      const limit = document.createElement('input'); limit.type = 'number'; limit.min = '1'; limit.max = '10000';
      limit.value = site.daily_pages; limit.setAttribute('aria-label', t('Daily page limit')); limit.style.width = '80px';
      li.append(info, button('Open window to log in / verify', async () => {
        await api('POST', `/${site.id}/window`); status.textContent = t('Log in yourself, then close all Wisp Chrome windows. I will continue automatically.');
      }, !!data.error || data.window_open),
      button('Handled', () => api('POST', `/${site.id}/handled`), data.window_open),
      button(site.state === 'paused' ? 'Resume' : 'Pause', () => api('PATCH', `/${site.id}`, { paused: site.state !== 'paused' })),
      limit, button('Save page limit', () => api('PATCH', `/${site.id}`, { daily_pages: Number(limit.value) })),
      button('Remove', () => api('DELETE', `/${site.id}`), data.window_open));
      list.append(li);
    }
    // Closing Chrome can return focus before the backend observes the closed window.
    // Poll only while the user has a login window open; stop when this section is removed.
    if (data.window_open) timer = setTimeout(() => {
      if (section.isConnected) refresh().catch(err => { status.textContent = t(err.message); });
    }, 750);
  };
  section.querySelector('[data-browser-form]').onsubmit = async e => {
    e.preventDefault(); const form = e.target, b = form.querySelector('button'); b.disabled = true;
    try {
      await api('POST', '', { domain: form.elements.domain.value.trim(), daily_pages: Number(form.elements.daily_pages.value) });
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
