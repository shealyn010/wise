import { t } from './i18n.js';

// The user's own servers (wisp/servers.py). Only added here: the agent can check them but never add or change one.
export async function serverSettings(container) {
  const section = document.createElement('section'); section.className = 'section';
  section.innerHTML = `<h2>Servers</h2><p>Servers your agent keeps an eye on. Checks are fixed and read-only and run without the model; a goal can watch a server and look closer when it goes down. Restarting a service always asks you.</p>
    <p class="faint">Break-in watch compares each check with what the server looked like when you added it: new open ports, root accounts, SSH keys, cron jobs, logins with a new key or a password, programs running from temp folders, coin miners, new containers. It reads only; it can't stop an attacker.</p>
    <form class="server-form" data-server-form>
      <input name="name" aria-label="Server name" placeholder="Name, e.g. blog" required>
      <input name="url" aria-label="URL to check" placeholder="URL to check (https://…)">
      <input name="ssh" aria-label="SSH user@host" placeholder="SSH user@host (optional)">
      <input name="ssh_key" aria-label="SSH key file" placeholder="SSH key file (optional)">
      <input name="services" aria-label="Services" placeholder="Services, e.g. nginx,app (optional)">
      <input name="interval_minutes" type="number" min="1" max="1440" value="5" aria-label="Check every (minutes)">
      <label><input type="checkbox" name="security" checked> <span>Watch for break-ins (needs SSH)</span></label>
      <button>Add server</button></form>
    <p role="status" data-server-status></p><ul class="mute-list" data-server-list></ul>`;
  container.append(section);
  const status = section.querySelector('[data-server-status]');
  const api = async (method, path = '', body) => {
    const r = await fetch('/api/servers' + path, { method, headers: { 'X-Wisp': '1', 'Content-Type': 'application/json' },
      body: body ? JSON.stringify(body) : undefined });
    const data = await r.json(); if (!r.ok) throw new Error(data.detail); return data;
  };
  const button = (label, fn) => {
    const b = document.createElement('button'); b.type = 'button'; b.textContent = t(label);
    b.onclick = async () => {
      b.disabled = true;
      try { await fn(); await refresh(); } catch (err) { status.textContent = t(err.message); } finally { b.disabled = false; }
    };
    return b;
  };
  const refresh = async () => {
    const rows = await api('GET'), list = section.querySelector('[data-server-list]'); list.replaceChildren();
    if (!rows.length) { const li = document.createElement('li'); li.textContent = t('No servers yet.'); list.append(li); }
    for (const s of rows) {
      const li = document.createElement('li'), info = document.createElement('span');
      const badge = document.createElement('span'); badge.className = `badge state-${s.state}`; badge.textContent = t(s.state);
      const name = document.createElement('b'); name.dataset.noI18n = ''; name.textContent = s.name + ' ';
      const detail = document.createElement('span'); detail.className = 'faint'; detail.dataset.noI18n = '';
      detail.textContent = ' ' + [s.url, s.ssh && `ssh ${s.ssh}`, s.services && `(${s.services})`].filter(Boolean).join(' · ')
        + (s.last ? ` — ${s.last.summary}` : '');
      info.append(name, badge, detail);
      if (s.watched_by_goals) { const w = document.createElement('span'); w.className = 'faint'; w.textContent = ' · ' + t('watched by a goal'); info.append(w); }
      if (s.security) { const w = document.createElement('span'); w.className = 'faint'; w.textContent = ' · ' + t(s.baseline_set ? 'watching for break-ins' : 'break-in watch: recording a baseline at the next check'); info.append(w); }
      if (s.alerts.length) {
        const box = document.createElement('div'); box.className = 'server-alerts';
        const head = document.createElement('b'); head.textContent = t('Signs of a break-in. Check these on the server; if they were you, accept them as normal.');
        const ul = document.createElement('ul');
        for (const a of s.alerts) { const x = document.createElement('li'); x.dataset.noI18n = ''; x.textContent = `${new Date(a.ts * 1000).toLocaleString()} — ${a.text}`; ul.append(x); }
        box.append(head, ul, button('It was me: accept as normal', () => api('POST', `/${s.id}/accept`)));
        info.append(box);
      }
      li.append(info, button('Check now', () => api('POST', `/${s.id}/check`)),
        button(s.enabled ? 'Pause' : 'Resume', () => api('PATCH', `/${s.id}`, { enabled: !s.enabled })),
        button('Remove', () => api('DELETE', `/${s.id}`)));
      list.append(li);
    }
  };
  section.querySelector('[data-server-form]').onsubmit = async e => {
    e.preventDefault(); const form = e.target, b = form.querySelector('button'); b.disabled = true;
    const v = n => form.elements[n].value.trim();
    try {
      await api('POST', '', { name: v('name'), url: v('url'), ssh: v('ssh'), ssh_key: v('ssh_key'), services: v('services'),
        interval_minutes: Number(v('interval_minutes') || 5), security: form.elements.security.checked });
      form.reset(); await refresh(); status.textContent = t('Server added.');
    } catch (err) { status.textContent = t(err.message); }
    finally { b.disabled = false; }
  };
  await refresh();
}
