export const initial = () => ({ busy: false, background: false, runs: [], approvals: [], bubble: '', main: null });
export function reduce(state, event) {
  const s = { ...state };
  if (event.type === 'snapshot') {
    s.busy = event.busy; s.background = event.status === 'Working in the background'; s.runs = event.running || [];
    s.approvals = event.pending_approvals || [];
    s.main = event.threads.find(t => t.kind === 'main')?.id;
  }
  if (event.type === 'status') { s.busy = !!event.busy; s.background = event.text === 'Working in the background'; }
  if (event.type === 'run') s.runs = event.running ? [...new Set([...s.runs, event.thread_id])] : s.runs.filter(id => id !== event.thread_id);
  if (event.type === 'approval' && event.approval) {
    s.approvals = s.approvals.filter(a => a.id !== event.approval.id);
    if (event.approval.status === 'pending') s.approvals.push(event.approval);
  }
  if (event.type === 'message' && event.message.role === 'agent' && ['text', 'notice', 'proactive', 'options', 'workflow_plan'].includes(event.message.kind)) s.bubble = event.message.content;
  return s;
}
export function animation(s) {
  if (s.approvals.length) return 'approval';
  if (s.background) return 'dozing';
  if (s.busy) return 'thinking';
  return 'idle';
}
