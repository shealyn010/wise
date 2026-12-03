import { t } from './i18n.js';

// Skills the user installed from a folder. Names and descriptions come from the skill's files: plain text, never
// HTML, never translated.
export async function skillSettings(container) {
  const section = document.createElement('section'); section.className = 'section';
  section.innerHTML = `<h2>Skills</h2>
    <p class="faint">Instructions for certain kinds of tasks (an interview self-introduction, a weekly report), in the Claude Code skill format: a folder with SKILL.md and the files it refers to. Your agent sees one line per skill and loads the rest only when a request matches. Install only skills you trust: your agent follows them, though they can't change what needs your OK.</p>
    <form class="row" data-skill-form><input name="path" aria-label="Skill folder path" placeholder="Skill folder path (contains SKILL.md)" required>
    <button>Install</button></form><p role="status" data-skill-status></p><div data-skill-list></div>`;
  container.append(section);
  const status = section.querySelector('[data-skill-status]');
  const api = async (method, path = '', body) => {
    const r = await fetch('/api/skills' + path, { method, headers: { 'X-Wisp': '1', 'Content-Type': 'application/json' },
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
    const skills = await api('GET'), list = section.querySelector('[data-skill-list]'); list.replaceChildren();
    if (!skills.length) list.append(el('p', t('No skills installed.')));
    for (const s of skills) {
      const box = el('div'); box.className = 'item'; box.style.cssText = 'display:block';
      const head = el('div'); head.className = 'row'; head.style.cssText = 'justify-content:space-between;gap:8px';
      const title = el('span'); title.append(el('b', s.name, true), document.createTextNode(` · ${s.files.length + 1} ${t('files')}`));
      const actions = el('span'); actions.style.cssText = 'display:flex;gap:14px;flex-shrink:0';
      actions.append(
        button('Update', async () => { await api('POST', '', { path: s.source, replace: true }); await refresh(); status.textContent = t('Skill updated.'); }),
        button(s.enabled ? 'Disable' : 'Enable', async () => { await api('PATCH', `/${s.id}`, { enabled: !s.enabled }); await refresh(); }),
        button('Remove', async () => { await api('DELETE', `/${s.id}`); await refresh(); status.textContent = t('Skill removed.'); }));
      head.append(title, actions); box.append(head);
      const desc = el('div', s.description.slice(0, 240), true); desc.className = 'faint'; box.append(desc);
      const src = el('div', s.source, true); src.className = 'faint'; box.append(src);
      if (!s.enabled) box.append(el('div', t('Off: your agent won’t use it.')));
      list.append(box);
    }
  };

  section.querySelector('[data-skill-form]').onsubmit = async e => {
    e.preventDefault(); const f = e.target, b = f.querySelector('button'); b.disabled = true;
    try { await api('POST', '', { path: f.elements.path.value.trim() }); f.reset(); await refresh(); status.textContent = t('Skill installed.'); }
    catch (err) { status.textContent = t(err.message); }
    finally { b.disabled = false; }
  };
  await refresh();
}
