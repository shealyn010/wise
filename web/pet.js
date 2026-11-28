import { initial, reduce, animation } from './pet-state.mjs';
import { setLang, t } from './i18n.js';
let state = initial();
const $ = s => document.querySelector(s);
async function api(path, method = 'GET', body) {
  const r = await fetch(path, { method, headers: { 'X-Wisp': '1', 'Content-Type': 'application/json' }, body: body === undefined ? undefined : JSON.stringify(body) });
  if (!r.ok) throw new Error(t('Connection unavailable'));
  return r.json();
}
function error(e) { $('#toast').textContent = e.message; $('#toast').hidden = false; }
function render() {
  $('#spirit').dataset.state = animation(state);
  $('#approvals').replaceChildren();
  for (const a of state.approvals) {
    const card = document.createElement('div'); card.className = 'approval';
    const label = document.createElement('div'); label.textContent = `${a.connector}.${a.method}\n${a.target}\n${a.purpose}\n${a.reason}\n${JSON.stringify(a.params, null, 2)}`;
    const scopes = document.createElement('select'); scopes.setAttribute('aria-label', 'Approval scope');
    for (const scope of a.options) { const o = document.createElement('option'); o.value = scope; o.textContent = scope; scopes.append(o); }
    card.append(label, scopes);
    for (const decision of ['allow', 'deny']) {
      const b = document.createElement('button'); b.textContent = t(decision === 'allow' ? 'Allow' : 'Deny');
      b.onclick = async () => { try { await api(`/api/approvals/${a.id}`, 'POST', { decision, scope: scopes.value }); await snapshot(); } catch (e) { error(e); } };
      card.append(b);
    }
    $('#approvals').append(card);
  }
}
function message(m) {
  if (m.thread_id !== state.main || m.kind === 'approval') return;
  const el = document.createElement('div'); el.className = `message ${m.role === 'user' ? 'user' : ''}`; el.textContent = m.content;
  $('#messages').append(el); $('#messages').scrollTop = $('#messages').scrollHeight;
}
async function snapshot() {
  const data = await api('/api/state'); state = reduce(state, { ...data, type: 'snapshot' });
  $('#name').textContent = data.profile.name;
  if (/^#[\da-f]{3,8}$/i.test(data.profile.color)) document.documentElement.style.setProperty('--agent', data.profile.color);
  await setLang(data.profile.language); render();
}
function toggle() { $('#chat').hidden = !$('#chat').hidden; window.wispWindow?.menu('chat'); }
$('#close').onclick = toggle;
$('#compose').onsubmit = async e => { e.preventDefault(); const text = $('#text').value.trim(); if (!text) return; try { await api(`/api/threads/${state.main}/messages`, 'POST', { text }); $('#text').value = ''; } catch (e) { error(e); } };
let drag;
$('#spirit').onpointerdown = e => { if (e.button !== 0) return; drag = { x: e.screenX, y: e.screenY, moved: false }; e.currentTarget.setPointerCapture(e.pointerId); };
$('#spirit').onpointermove = e => { if (!drag) return; const x = e.screenX - drag.x, y = e.screenY - drag.y; if (Math.abs(x) + Math.abs(y) > 3 || drag.moved) { drag.moved = true; window.wispWindow?.drag(x, y); drag.x = e.screenX; drag.y = e.screenY; } };
$('#spirit').onpointerup = () => { if (!drag) return; if (!drag.moved) toggle(); else window.wispWindow?.menu('snap'); drag = null; };
$('#spirit').onpointercancel = () => { drag = null; };
document.oncontextmenu = e => { e.preventDefault(); window.wispWindow?.menu('menu'); };
async function boot() {
  await snapshot();
  for (const m of await api(`/api/threads/${state.main}/messages?limit=30`)) message(m);
  const events = new EventSource('/api/events');
  events.onopen = () => snapshot().catch(error);
  events.onmessage = async e => {
    const event = JSON.parse(e.data); state = reduce(state, event);
    if (event.type === 'message') { message(event.message); if (event.message.role === 'agent' && state.bubble) { $('#toast').textContent = state.bubble; $('#toast').hidden = false; } }
    if (event.type === 'profile') await snapshot(); render();
  };
  events.onerror = () => error(new Error(t('Reconnecting…')));
}
boot().catch(error);
