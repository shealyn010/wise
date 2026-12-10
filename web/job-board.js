import { t } from './i18n.js';

// The job pool (wisp/career.py): postings a job-search goal found, deduped, re-checked, each pushed once.
// Status and the reason for turning one down are the user's: they shape what the goal looks for next.
// "Greeting" and "Learning plan" ask in the main chat, where the job-coach skill writes them from the JD and resume.
const STATUSES = ['new', 'interested', 'applied', 'interview', 'offer', 'declined', 'rejected', 'closed'];

const OPEN = ['new', 'interested', 'applied', 'interview', 'offer'];

export async function jobBoard(container, ask) {
  const r = await fetch('/api/jobs', { headers: { 'X-Wisp': '1' } });
  if (!r.ok || !container.isConnected) return;
  const data = await r.json();
  if (!data.total) return;  // nothing until a goal saves a posting
  const section = document.createElement('details'); section.className = 'section job-board'; section.open = true;
  const summary = document.createElement('summary');
  summary.textContent = t(`Job pool (${data.total}, ${data.pushed} sent to you)`);
  const status = document.createElement('p'); status.setAttribute('role', 'status');
  const list = document.createElement('ul'); list.className = 'mute-list';
  for (const j of data.jobs) {
    const li = document.createElement('li'), info = document.createElement('span');
    const title = document.createElement(j.url ? 'a' : 'b'); title.dataset.noI18n = '';
    title.textContent = `${j.company} · ${j.title}${j.city ? ' · ' + j.city : ''}`;
    if (j.url) { title.href = j.url; title.target = '_blank'; title.rel = 'noopener noreferrer'; }
    const faint = document.createElement('span'); faint.className = 'faint';
    faint.textContent = ' ' + [j.pushed_at && t('sent to you'), j.changed_at && t('JD changed'), j.other_urls && t('also on other sites')]
      .filter(Boolean).join(' · ');
    info.append(title, faint);
    if (j.reason) { const why = document.createElement('span'); why.className = 'faint'; why.dataset.noI18n = ''; why.textContent = ` — ${j.reason}`; info.append(why); }
    const pick = document.createElement('select'); pick.setAttribute('aria-label', t('Status'));
    for (const s of STATUSES) { const o = document.createElement('option'); o.value = s; o.textContent = t(s); o.selected = s === j.status; pick.append(o); }
    pick.onchange = async () => {
      const body = { status: pick.value };
      if (pick.value === 'declined') body.reason = (window.prompt(t('Why not this one? (used for later searches)')) || '').trim();
      const res = await fetch(`/api/jobs/${j.id}`, { method: 'PATCH', headers: { 'X-Wisp': '1', 'Content-Type': 'application/json' },
        body: JSON.stringify(body) });
      status.textContent = res.ok ? t('Saved.') : t((await res.json()).detail || 'Error');
    };
    const side = document.createElement('span'); side.className = 'job-side'; side.append(pick);
    li.append(info, side);
    if (ask && OPEN.includes(j.status)) {
      const name = `#${j.id} ${j.company} · ${j.title}`;
      for (const [label, text] of [['Greeting', `用 job-coach 给岗位 ${name} 写一段打招呼语`],
                                   ['Learning plan', `用 job-coach 对照我的简历，分析岗位 ${name} 的差距和学习路线`]]) {
        const b = document.createElement('button'); b.type = 'button'; b.className = 'link'; b.textContent = t(label);
        b.onclick = () => ask(text);
        side.append(b);
      }
    }
    list.append(li);
  }
  section.append(summary, status, list);
  container.append(section);
}
