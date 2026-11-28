// Credential fields are never populated from the server or localStorage.
export async function channelSettings(container) {
  const api = async (path, method = 'GET', body) => {
    const r = await fetch(path, { method, headers: { 'X-Wisp': '1', 'Content-Type': 'application/json' }, body: body === undefined ? undefined : JSON.stringify(body) });
    if (!r.ok) throw new Error((await r.json()).detail || 'Channel configuration failed');
    return r.json();
  };
  const section = document.createElement('section'); section.className = 'section';
  section.innerHTML = `<h2>Telegram bot</h2><p>Opt-in: mapped conversations and approval details leave this machine via Telegram. Private chats only. Tokens stay outside agent memory.</p>
    <form class="form-grid"><label>Bot token</label><input name="token" type="password" autocomplete="off" placeholder="Leave blank to keep current token">
    <label>Allowed user IDs</label><input name="allowed" placeholder="Comma-separated Telegram user IDs">
    <label>Conversation</label><select name="mode"><option value="side">Separate Telegram thread</option><option value="main">Main (shares Main conversation with Telegram)</option></select>
    <span></span><div class="row"><button class="primary">Save Telegram</button><button type="button" name="pair">Create pairing code</button><button type="button" name="clear">Remove saved token</button></div></form><p class="faint" role="status"></p>`;
  container.append(section);
  const form = section.querySelector('form'), status = section.querySelector('[role=status]');
  const refresh = async () => {
    const s = (await api('/api/channels')).telegram;
    form.elements.allowed.value = s.allowed.join(', '); form.elements.mode.value = s.mode;
    status.textContent = `${s.configured ? 'Configured' : 'Not configured'}${s.environment ? ' · environment token overrides saved token' : ''}`;
  };
  form.onsubmit = async e => {
    e.preventDefault();
    try {
      const data = { allowed: form.elements.allowed.value.split(',').map(s => s.trim()).filter(Boolean), mode: form.elements.mode.value };
      if (form.elements.token.value) data.token = form.elements.token.value;
      await api('/api/channels/telegram', 'PUT', data); form.elements.token.value = ''; await refresh();
    } catch (e) { status.textContent = e.message; }
  };
  form.elements.pair.onclick = async () => {
    try { const data = await api('/api/channels/telegram/pair', 'POST', {}); status.textContent = `Send /pair ${data.code} privately to your bot within 5 minutes. Single use.`; }
    catch (e) { status.textContent = e.message; }
  };
  form.elements.clear.onclick = async () => {
    try { await api('/api/channels/telegram', 'PUT', { token: '', allowed: [], mode: 'side' }); form.elements.token.value = ''; await refresh(); }
    catch (e) { status.textContent = e.message; }
  };
  await refresh();
  await qqSettings(container, api);
}

async function qqSettings(container, api) {
  const section = document.createElement('section'); section.className = 'section';
  section.innerHTML = `<h2>QQ bot</h2><p>Opt-in: mapped conversations leave this machine via QQ. Requires official WebSocket and C2C permissions. Approve only in the desktop app.</p>
    <form class="form-grid"><label>QQ AppID</label><input name="app_id" autocomplete="off">
    <label>QQ AppSecret</label><input name="secret" type="password" autocomplete="off" placeholder="Leave blank to keep current secret">
    <label>Allowed OpenIDs</label><input name="allowed" placeholder="Comma-separated QQ user OpenIDs">
    <label>Conversation</label><select name="mode"><option value="side">Separate QQ thread</option><option value="main">Main (shares Main conversation with QQ)</option></select>
    <label>QQ sandbox</label><input type="checkbox" name="sandbox">
    <span></span><div class="row"><button class="primary">Save QQ</button><button type="button" name="clear">Remove saved QQ secret</button></div></form><p class="faint" role="status"></p>`;
  container.append(section);
  const form = section.querySelector('form'), status = section.querySelector('[role=status]');
  const refresh = async () => {
    const s = (await api('/api/channels')).qq;
    form.elements.app_id.value = s.app_id;
    form.elements.allowed.value = s.allowed.join(', '); form.elements.mode.value = s.mode; form.elements.sandbox.checked = s.sandbox;
    status.textContent = `${s.configured ? 'Configured' : 'Not configured'} · ${s.running ? 'Running' : 'Stopped'}${s.environment ? ' · environment secret overrides saved secret' : ''}`;
  };
  form.onsubmit = async e => {
    e.preventDefault();
    try {
      const data = { app_id: form.elements.app_id.value.trim(), allowed: form.elements.allowed.value.split(',').map(s => s.trim()).filter(Boolean), mode: form.elements.mode.value, sandbox: form.elements.sandbox.checked };
      if (form.elements.secret.value) data.secret = form.elements.secret.value;
      await api('/api/channels/qq', 'PUT', data); form.elements.secret.value = ''; await refresh();
    } catch (e) { status.textContent = e.message; }
  };
  form.elements.clear.onclick = async () => {
    try { await api('/api/channels/qq', 'PUT', { app_id: '', secret: '', allowed: [], mode: 'side' }); form.elements.secret.value = ''; await refresh(); }
    catch (e) { status.textContent = e.message; }
  };
  await refresh();
}
