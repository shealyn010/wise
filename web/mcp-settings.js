import { t } from './i18n.js';

// Your own systems as MCP servers. Everything a server says about itself (tool names, descriptions) is shown as
// plain text, never as HTML, and never translated.
const MODES = [['ask', 'Needs your OK'], ['read', 'Read-only: runs freely'], ['off', 'Off']];

export async function mcpSettings(container) {
  const section = document.createElement('section'); section.className = 'section';
  section.innerHTML = `<h2 style="margin:24px 0 6px">Your systems (MCP)</h2>
    <p class="faint">Connect your own projects (a ticket tracker, a job board, a repo) as MCP servers. Each one is a command that runs on this computer, so only you can add it. Every tool needs your OK until you mark it read-only; the server's own claim is only a hint.</p>
    <form class="mcp-form" data-mcp-form style="display:grid;gap:6px;max-width:640px">
      <input name="name" aria-label="Name" placeholder="Name, e.g. workmind" required>
      <input name="command" aria-label="Command" placeholder="Command, e.g. python or npx" required>
      <textarea name="args" rows="2" aria-label="Arguments" placeholder="Arguments, one per line"></textarea>
      <textarea name="env" rows="2" aria-label="Environment" placeholder="Environment, KEY=value per line; use secret:NAME for a stored credential"></textarea>
      <input name="description" aria-label="What it is" placeholder="What it is, in a few words (the agent sees this)">
      <div><button>Add and connect</button></div>
    </form>
    <p role="status" data-mcp-status></p><div data-mcp-list></div>`;
  container.append(section);
  const status = section.querySelector('[data-mcp-status]');
  const api = async (method, path = '', body) => {
    const r = await fetch('/api/mcp/servers' + path, { method, headers: { 'X-Wisp': '1', 'Content-Type': 'application/json' },
      body: body ? JSON.stringify(body) : undefined });
    const data = await r.json(); if (!r.ok) throw new Error(data.detail); return data;
  };
  const el = (tag, text, raw) => { const e = document.createElement(tag); if (text != null) e.textContent = text; if (raw) e.dataset.noI18n = ''; return e; };
  const button = (label, fn) => {
    const b = el('button', t(label)); b.type = 'button'; b.className = 'link';
    b.onclick = async () => { b.disabled = true; try { await fn(); } catch (err) { status.textContent = t(err.message); } finally { b.disabled = false; } };
    return b;
  };

  const refresh = async () => {
    const servers = await api('GET'), list = section.querySelector('[data-mcp-list]'); list.replaceChildren();
    if (!servers.length) list.append(el('p', t('No systems connected yet.')));
    for (const s of servers) {
      const box = el('div'); box.className = 'item'; box.style.cssText = 'display:block';
      const head = el('div'); head.className = 'row'; head.style.cssText = 'justify-content:space-between;gap:8px';
      const title = el('span'); title.append(el('b', s.name, true), document.createTextNode(' '), el('span', s.description, true));
      const actions = el('span'); actions.style.cssText = 'display:flex;gap:14px;flex-shrink:0';
      actions.append(
        button('Refresh tools', async () => { await api('POST', `/${s.id}/refresh`); await refresh(); status.textContent = t('Tools refreshed.'); }),
        button(s.enabled ? 'Disable' : 'Enable', async () => { await api('PATCH', `/${s.id}`, { enabled: !s.enabled }); await refresh(); }),
        button('Remove', async () => { await api('DELETE', `/${s.id}`); await refresh(); status.textContent = t('System removed.'); }));
      head.append(title, actions); box.append(head);
      const cmd = el('div', [s.command, ...s.args].join(' '), true); cmd.className = 'faint'; box.append(cmd);
      if (s.error) { const err = el('div', s.error, true); err.style.color = 'var(--deny)'; box.append(err); }
      if (!s.enabled) box.append(el('div', t('Disabled: the agent can’t use it.')));
      const ul = el('ul'); ul.className = 'mute-list';
      for (const tool of s.tools) {
        const li = el('li'), name = el('span', tool.name, true), desc = el('span', ' — ' + (tool.description || '').slice(0, 160), true);
        desc.className = 'faint';
        const sel = el('select'); sel.style.cssText = 'width:auto;flex-shrink:0'; sel.setAttribute('aria-label', `${s.name}/${tool.name}`);
        for (const [v, label] of MODES) { const o = el('option', t(label)); o.value = v; o.selected = tool.mode === v; sel.append(o); }
        sel.onchange = async () => {
          try { await api('PATCH', `/${s.id}`, { tools: { [tool.name]: sel.value } }); status.textContent = t('Saved.'); }
          catch (err) { status.textContent = t(err.message); }
        };
        const left = el('span'); left.append(name, desc);
        if (tool.hint_read) { const h = el('span', ' ' + t('(the server says read-only)')); h.className = 'faint'; left.append(h); }
        if (tool.stats) {  // last 30 days: how often, how reliably, how fast
          const st = tool.stats, sec = v => (v / 1000).toFixed(v < 10000 ? 1 : 0) + 's';
          const line = el('div', `${st.calls} ${t('calls')} · ${t('success rate')} ${Math.round(st.success_rate * 100)}% · p50 ${sec(st.p50_ms)} · p95 ${sec(st.p95_ms)}`
            + (st.unknown ? ` · ${st.unknown} ${t('without an answer')}` : ''), true);
          line.className = 'faint'; left.append(line);
        }
        li.append(left, sel); ul.append(li);
      }
      box.append(ul); list.append(box);
    }
  };

  section.querySelector('[data-mcp-form]').onsubmit = async e => {
    e.preventDefault(); const f = e.target, b = f.querySelector('button'); b.disabled = true;
    const lines = v => v.split('\n').map(x => x.trim()).filter(Boolean);
    const env = Object.fromEntries(lines(f.elements.env.value).map(l => { const i = l.indexOf('='); return [l.slice(0, i).trim(), l.slice(i + 1).trim()]; }));
    try {
      const s = await api('POST', '', { name: f.elements.name.value.trim(), command: f.elements.command.value.trim(),
        args: lines(f.elements.args.value), env, description: f.elements.description.value.trim() });
      f.reset(); await refresh();
      status.textContent = s.error ? t('Saved, but it didn’t start:') + ' ' + s.error : t('Connected. Mark the tools that only read as read-only.');
    } catch (err) { status.textContent = t(err.message); }
    finally { b.disabled = false; }
  };
  await refresh();
}
