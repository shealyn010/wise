import { initial, reduce, animation } from './pet-state.mjs';
import { setLang, t } from './i18n.js';
import { md } from './markdown.js';
import { defaultScope, describe, headline, scopeLabel } from './approval-text.js';
import { hydrateWorkflowCard } from './workflow-card.js';
let state = initial();
const $ = s => document.querySelector(s);
async function api(path, method = 'GET', body) {
  const r = await fetch(path, { method, headers: { 'X-Wisp': '1', 'Content-Type': 'application/json' }, body: body === undefined ? undefined : JSON.stringify(body) });
  if (!r.ok) throw new Error(t('Connection unavailable'));
  return r.json();
}
let bubbleTimer, lastMail = null;
function chatOpen() { return !$('#chat').hidden; }
function showBubble(text) {
  if (chatOpen() || !text) return;  // with chat open the message is already in the conversation
  const box = $('#toast');
  const plain = text.replace(/\*\*|__|`/g, '').replace(/^#+\s*/gm, '');  // the bubble is a plain-text preview
  box.textContent = plain.length > 160 ? plain.slice(0, 157) + '…' : plain;
  box.hidden = false;
  window.wispWindow?.menu('bubble');
  clearTimeout(bubbleTimer);
  bubbleTimer = setTimeout(hideBubble, 8000);
}
function hideBubble() {
  clearTimeout(bubbleTimer);
  if ($('#toast').hidden) return;
  $('#toast').hidden = true;
  if (!chatOpen()) window.wispWindow?.menu('unbubble');
}
function error(e) {
  if (!chatOpen()) return showBubble(e.message);
  const el = document.createElement('div'); el.className = 'message notice'; el.textContent = e.message;
  $('#messages').append(el); $('#messages').scrollTop = $('#messages').scrollHeight;
}
function render() {
  $('#spirit').dataset.state = animation(state);
  $('#approvals').replaceChildren();
  for (const a of state.approvals) {
    const card = document.createElement('div'); card.className = 'approval';
    const who = document.createElement('div'); who.className = 'why'; who.textContent = t(headline(a, !!(a.task_id || a.goal_id)));
    const what = document.createElement('strong'); what.textContent = t(describe(a));
    const why = document.createElement('div'); why.className = 'why'; why.textContent = t(a.reason || '');
    // Everything the action will do stays one click away: nothing about it is hidden or truncated.
    const details = document.createElement('details');
    const summary = document.createElement('summary'); summary.textContent = t('Details');
    const full = document.createElement('pre');
    full.textContent = `${a.connector}.${a.method} → ${a.target}\n${JSON.stringify(a.params, null, 2)}`;
    details.append(summary, full);
    const row = document.createElement('div'); row.className = 'row';
    const scopes = document.createElement('select'); scopes.setAttribute('aria-label', 'Approval scope');
    for (const scope of a.options) {
      const o = document.createElement('option'); o.value = scope; o.textContent = t(scopeLabel(scope, a)); scopes.append(o);
    }
    scopes.value = defaultScope(a);
    row.append(scopes);
    card.append(who, what, why, details, row);
    for (const decision of ['allow', 'deny']) {
      const b = document.createElement('button'); b.textContent = t(decision === 'allow' ? 'Allow' : 'Deny');
      if (decision === 'deny') b.className = 'deny';
      b.onclick = async () => { try { await api(`/api/approvals/${a.id}`, 'POST', { decision, scope: scopes.value }); await snapshot(); } catch (e) { error(e); } };
      row.append(b);
    }
    $('#approvals').append(card);
  }
}
function message(m) {
  if (m.thread_id !== state.main || m.kind === 'approval') return;
  const el = document.createElement('div'); el.className = `message ${m.role === 'user' ? 'user' : 'agent'}`;
  // Agent text uses the app's safe Markdown (everything escaped first, small tag whitelist); user text stays plain.
  // Notices are fixed text written by Wisp itself, so they're translated (plain text).
  if (m.kind === 'workflow_plan') {
    el.classList.add('approval'); el.dataset.wfCard = Number(m.meta.workflow_id);
    const title = document.createElement('strong'); title.textContent = t('Run this workflow?');
    const plan = document.createElement('pre'); plan.textContent = m.content;
    const row = document.createElement('div'); row.className = 'row'; row.dataset.wfActions = '';
    el.append(title, plan, row);
    hydrateWorkflowCard(el, api, t, error);
  }
  else if (m.kind === 'notice') { el.classList.add('notice'); el.textContent = t(m.content); }
  else if (m.role === 'user') el.textContent = m.content; else el.innerHTML = md(m.content);
  $('#messages').append(el); $('#messages').scrollTop = $('#messages').scrollHeight;
}
async function snapshot() {
  const data = await api('/api/state'); state = reduce(state, { ...data, type: 'snapshot' });
  $('#name').textContent = data.profile.name;
  $('#text').placeholder = `Talk to ${data.profile.name} · /pro for the stronger model`;  // translated by i18n.js
  // A chosen avatar replaces the built-in creature; the float/think animations and the "!" sign still apply.
  const face = $('.face-img'), id = Number(data.profile.avatar_id) || 0;
  if (id) face.setAttribute('href', `/api/avatars/${id}/image`); else face.removeAttribute('href');
  $('#spirit').toggleAttribute('data-avatar', !!id);
  if (/^#[\da-f]{3,8}$/i.test(data.profile.color)) document.documentElement.style.setProperty('--agent', data.profile.color);
  await setLang(data.profile.language); render();
}
function toggle() {
  clearTimeout(bubbleTimer); $('#toast').hidden = true;  // the chat window replaces the bubble size
  $('#chat').hidden = !$('#chat').hidden; window.wispWindow?.menu('chat');
  // History was loaded while the chat was hidden (scrolling had no effect then): jump to the latest message.
  if (chatOpen()) requestAnimationFrame(() => requestAnimationFrame(() => { $('#messages').scrollTop = $('#messages').scrollHeight; }));
}
$('#toast').onclick = () => {
  hideBubble(); if (!chatOpen()) toggle();
  if (lastMail) { $('#text').value = `帮我看看这封邮件（#${lastMail}）`; lastMail = null; $('#text').focus(); }  // prefilled, not sent
};
$('#close').onclick = toggle;
$('#compose').onsubmit = async e => { e.preventDefault(); const text = $('#text').value.trim(); if (!text) return; try { await api(`/api/threads/${state.main}/messages`, 'POST', { text }); $('#text').value = ''; } catch (e) { error(e); } };
let drag;
let dragFrame = 0;
$('#spirit').onpointerdown = e => {
  if (e.button !== 0) return;
  drag = { x: e.screenX, y: e.screenY, moved: false };
  e.currentTarget.setPointerCapture(e.pointerId);
  window.wispWindow?.menu('drag-start');  // the main process remembers where cursor and window started
};
$('#spirit').onpointermove = e => {
  if (!drag) return;
  if (!drag.moved && Math.abs(e.screenX - drag.x) + Math.abs(e.screenY - drag.y) <= 3) return;  // still a click
  drag.moved = true;
  if (!dragFrame) dragFrame = requestAnimationFrame(() => { dragFrame = 0; window.wispWindow?.menu('drag-move'); });
};
$('#spirit').onpointerup = () => { if (!drag) return; if (!drag.moved) toggle(); else window.wispWindow?.menu('snap'); drag = null; };
$('#spirit').onpointercancel = () => { drag = null; };
document.oncontextmenu = e => { e.preventDefault(); window.wispWindow?.menu('menu'); };
async function boot() {
  await snapshot();
  for (const m of await api(`/api/threads/${state.main}/messages?limit=30`)) message(m);
  const events = new EventSource('/api/events');
  events.onopen = () => {
    snapshot().catch(error);
    document.querySelectorAll('[data-wf-card]').forEach(box => hydrateWorkflowCard(box, api, t, error));
  };
  events.onmessage = async e => {
    const event = JSON.parse(e.data); state = reduce(state, event);
    if (event.type === 'mail_notify') {
      // From an email: plain text only (showBubble uses textContent), clearly marked as mail.
      const mailbox = event.label || event.account;
      const notice = `📬 ${mailbox ? `[${mailbox}] ` : ''}${event.sender.replace(/\s*<.*>$/, '')}: ${event.summary || event.subject}`;
      showBubble(notice);
      lastMail = event.mail_id;
      if (document.hidden) window.wispWindow?.notify(notice);
    }
    if (event.type === 'message') { message(event.message); if (event.message.role === 'agent' && state.bubble) showBubble(state.bubble); }
    if (event.type === 'workflows') document.querySelectorAll(`[data-wf-card="${Number(event.id)}"]`)
      .forEach(box => hydrateWorkflowCard(box, api, t, error));
    if (event.type === 'profile') await snapshot(); render();
  };
  events.onerror = () => error(new Error(t('Reconnecting…')));
}
boot().catch(error);
