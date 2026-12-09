// Shared wording for approval cards (main window and pet): who is asking, what exactly, and what each choice covers.
// All strings are English here and translated by i18n.js; callers put them in the page with textContent / esc().

export function hostOf(url) {
  try { return new URL(url).hostname; } catch { return ""; }
}

function host(a) { return a.connector === "web" ? hostOf(a.target) : ""; }

export function scopeLabel(scope, a) {
  if (a.connector === 'computer' && a.method === 'browse' && scope === 'once') {
    return 'Allow read-only browsing for 20 minutes';
  }
  if (a.connector === 'files' && a.method === 'read') {
    if (scope === 'hour') return 'Allow this folder for 1 hour';
    if (scope === 'always') return 'Always allow this folder';
  }
  const h = host(a);
  switch (scope) {
    case "once": return "Allow just this once";
    case "run": return "Allow for the rest of this reply";
    case "task": return h ? `Let this task reach ${h} from now on` : "Allow this for this task from now on";
    case "goal": return h ? `Let this goal reach ${h} from now on` : "Allow this for this goal from now on";
    case "hour": return h ? `Allow ${h} for 1 hour` : "Allow for 1 hour";
    case "always": return h ? `Always allow ${h}` : "Always allow this";
    default: return scope;
  }
}

// A background task asks again on every run unless it is allowed for the task, so that is the preselected
// choice there (still only for this one task, and only this site for web requests). Everything else: once.
// Mouse and keyboard steps are always preselected "once": a longer choice must be the user's deliberate pick.
export function defaultScope(a) {
  const opts = a.options || ["once"];
  if (a.connector === "computer") return "once";
  if (a.task_id && opts.includes("task")) return "task";
  if (a.goal_id && opts.includes("goal")) return "goal";
  return "once";
}

export function headline(a, background) {
  if (a.source && a.task_id) return `Your background task “${a.source}” needs your OK`;
  if (a.source && a.goal_id) return `Your goal “${a.source}” needs your OK`;
  if (a.source) return `Your workflow step “${a.source}” needs your OK`;  // "<workflow title> · <step id>"
  return background ? "A background task needs your OK" : "Needs your OK";
}

export function describe(a) {
  const m = /^GET (https?:\/\/\S+)$/.exec(a.purpose || "");
  return m ? `Read the web page ${m[1]}` : (a.purpose || `${a.connector}.${a.method}`);
}
