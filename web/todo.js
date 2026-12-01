// Desktop to-do board. Every dynamic string goes through textContent (to-dos can be written by the agent).
import { setLang, t } from './i18n.js';
import { recentItem, setTimeZone } from './proactive-settings.js';
const $ = (s) => document.querySelector(s);
async function api(path, method = 'GET', body) {
  const r = await fetch(path, { method, headers: { 'X-Wisp': '1', 'Content-Type': 'application/json' }, body: body === undefined ? undefined : JSON.stringify(body) });
  if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || t('Connection unavailable'));
  return r.json();
}
const el = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text !== undefined) e.textContent = text; return e; };
const shortDate = (iso) => { const d = new Date(`${iso}T00:00`); return isNaN(d) ? iso : `${d.getMonth() + 1}/${d.getDate()}`; };

function todoItem(item) {
  const li = el('li', item.overdue ? 'overdue' : item.today ? 'today' : '');
  const box = document.createElement('input'); box.type = 'checkbox'; box.checked = !!item.done;
  box.setAttribute('aria-label', item.text);
  box.onchange = () => api(`/api/todos/${item.id}`, 'PATCH', { done: box.checked }).catch(fail);
  const text = el('span', 'text', item.text);
  li.append(box, text);
  if (item.due) li.append(el('span', 'due', shortDate(item.due)));
  if (item.source === 'agent') li.title = t('Added by your agent');
  const del = el('button', 'del', '×'); del.setAttribute('aria-label', t('Delete'));
  del.onclick = () => api(`/api/todos/${item.id}`, 'DELETE').catch(fail);
  li.append(del);
  return li;
}

async function render() {
  const b = await api('/api/board');
  const list = $('#todos'); list.replaceChildren(...b.todos.map(todoItem));
  $('#empty').hidden = b.todos.length > 0;
  $('#approvals-box').hidden = !b.approvals;
  $('#approvals').textContent = b.approvals === 1 ? t('1 action waiting for your approval') : t(`${b.approvals} actions waiting for your approval`);
  $('#today-box').hidden = !b.today.length;
  $('#today').replaceChildren(...b.today.map((e) => el('li', '', `${e.start.slice(11, 16)} ${e.title}`)));
  $('#goals-box').hidden = !b.goals.length;
  $('#goals').replaceChildren(...b.goals.map((g) => { const li = el('li'); li.append(el('b', '', g.title), el('span', 'faint', ` · ${g.next}`)); return li; }));
  $('#done-box').hidden = !b.done.length;
  $('#done').replaceChildren(...b.done.map(todoItem));
  // The last thing the background side did, even when it decided to stay quiet.
  $('#latest-box').hidden = !b.latest;
  $('#latest').replaceChildren(...(b.latest ? [recentItem(b.latest)] : []));
}
function fail(err) { const p = $('#empty'); p.hidden = false; p.textContent = err.message; }

$('#add').onsubmit = async (e) => {
  e.preventDefault();
  const text = $('#text').value.trim();
  if (!text) return;
  try { await api('/api/todos', 'POST', { text, due: $('#due').value }); $('#text').value = ''; $('#due').value = ''; }
  catch (err) { fail(err); }
};
const send = (action) => window.wispTodo?.send(action);
$('#hide').onclick = () => send('hide');
$('#open').onclick = () => send('open');
$('#approvals').onclick = () => send('open');
$('#pin').onclick = () => { const on = $('#pin').getAttribute('aria-pressed') !== 'true'; $('#pin').setAttribute('aria-pressed', String(on)); send(on ? 'pin' : 'unpin'); };
window.wispTodo?.onPinned?.((on) => $('#pin').setAttribute('aria-pressed', String(!!on)));

async function boot() {
  const state = await api('/api/state');
  await setLang(state.profile.language);
  if (/^#[\da-f]{3,8}$/i.test(state.profile.color)) document.documentElement.style.setProperty('--agent', state.profile.color);
  setTimeZone(state.profile.timezone);
  $('#date').textContent = new Date().toLocaleDateString(state.profile.language === 'zh' ? 'zh-CN' : undefined, { month: 'short', day: 'numeric', weekday: 'short', ...(state.profile.timezone ? { timeZone: state.profile.timezone } : {}) });
  await render();
  const events = new EventSource('/api/events');
  events.onopen = () => render().catch(fail);
  let pending;
  events.onmessage = (e) => {
    const type = JSON.parse(e.data).type;
    if (['todos', 'goals', 'approval', 'approvals', 'snapshot'].includes(type)) {
      clearTimeout(pending); pending = setTimeout(() => render().catch(fail), 150);
    }
    if (type === 'profile') boot();
  };
  setInterval(() => render().catch(fail), 60000);  // the day rolls over; overdue marks update
}
boot().catch(fail);
