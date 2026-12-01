import { t } from './i18n.js';

export async function fileSettings(container) {
  const section = document.createElement('section'); section.className = 'section';
  section.innerHTML = `<h2>Accessible folders</h2><p>Choose folders your agent may read. Each folder needs your permission. Files stay read-only.</p>
    <form class="row" data-folders-form><input name="path" aria-label="Folder path" placeholder="Absolute folder path" required>
    <button>Add folder</button></form><p role="status" data-folders-status></p><ul class="mute-list" data-folders-list></ul>`;
  container.append(section);
  const status = section.querySelector('[data-folders-status]');
  const api = async (method, path = '', body) => {
    const r = await fetch('/api/files/folders' + path, { method, headers: { 'X-Wisp': '1', 'Content-Type': 'application/json' },
      body: body ? JSON.stringify(body) : undefined });
    const data = await r.json(); if (!r.ok) throw new Error(data.detail); return data;
  };
  const refresh = async () => {
    const folders = await api('GET'), list = section.querySelector('[data-folders-list]'); list.replaceChildren();
    if (!folders.length) { const li = document.createElement('li'); li.textContent = t('No accessible folders.'); list.append(li); }
    for (const folder of folders) {
      const li = document.createElement('li'), name = document.createElement('span'), remove = document.createElement('button');
      name.dataset.noI18n = ''; name.textContent = folder.path; remove.type = 'button'; remove.textContent = t('Remove');
      remove.onclick = async () => {
        remove.disabled = true;
        try { await api('DELETE', '/' + encodeURIComponent(folder.id)); await refresh(); status.textContent = t('Folder removed.'); }
        catch (err) { status.textContent = t(err.message); remove.disabled = false; }
      };
      li.append(name, remove); list.append(li);
    }
  };
  section.querySelector('[data-folders-form]').onsubmit = async e => {
    e.preventDefault(); const form = e.target, button = form.querySelector('button'); button.disabled = true;
    try { await api('POST', '', { path: form.elements.path.value.trim() }); form.reset(); await refresh(); status.textContent = t('Folder added.'); }
    catch (err) { status.textContent = t(err.message); }
    finally { button.disabled = false; }
  };
  await refresh();
}
