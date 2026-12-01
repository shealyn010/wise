// Both the full app and the desktop chat use the same user-only plan controls.
const STATUS = { running: 'Running', waiting: 'Waiting for your OK', done: 'Done', failed: 'Failed', cancelled: 'Cancelled' };
const requests = new WeakMap();

export async function hydrateWorkflowCard(box, api, t = s => s, onError = () => {}) {
  if (!box) return;
  const request = {};
  requests.set(box, request);
  let wf;
  try { wf = await api(`/api/workflows/${Number(box.dataset.wfCard)}`); }
  catch (err) { if (requests.get(box) === request) onError(err); return; }
  if (requests.get(box) !== request) return;  // a newer SSE refresh already won
  const row = box.querySelector('[data-wf-actions]');
  row.replaceChildren();
  if (wf.status !== 'waiting') {
    const status = document.createElement('span'); status.className = 'faint';
    status.textContent = t(STATUS[wf.status] || wf.status); row.append(status);
    return;
  }
  for (const approve of [true, false]) {
    const b = document.createElement('button'); b.className = approve ? 'primary' : 'link';
    b.textContent = t(approve ? 'Run' : 'Cancel');
    b.onclick = async () => {
      for (const button of row.querySelectorAll('button')) button.disabled = true;
      try { await api(`/api/workflows/${Number(box.dataset.wfCard)}/resume`, 'POST', { approve }); }
      catch (err) { onError(err); }
      await hydrateWorkflowCard(box, api, t, onError);
    };
    row.append(b);
  }
}
