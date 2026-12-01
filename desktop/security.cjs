let ORIGIN = 'http://127.0.0.1:8765';
// The desktop app picks its own free port at startup (8765 may belong to another program).
function setOrigin(port) {
  if (!Number.isInteger(port) || port < 1024 || port > 65535) throw new Error('bad port');
  ORIGIN = `http://127.0.0.1:${port}`;
}
function origin() { return ORIGIN; }
function local(url) {
  try { return new URL(url).origin === ORIGIN; } catch { return false; }
}
function external(url) {
  try { return ['http:', 'https:'].includes(new URL(url).protocol); } catch { return false; }
}
function snap(bounds, area) {
  const x = Math.max(area.x, Math.min(bounds.x, area.x + area.width - bounds.width));
  const y = Math.max(area.y, Math.min(bounds.y, area.y + area.height - bounds.height));
  return { x: x - area.x < 24 ? area.x : area.x + area.width - bounds.width - x < 24 ? area.x + area.width - bounds.width : x,
    y: y - area.y < 24 ? area.y : area.y + area.height - bounds.height - y < 24 ? area.y + area.height - bounds.height : y };
}
// Any frame (artifact iframes included) may only navigate within Wisp's own origin. In a browser an artifact
// can navigate its own frame to an outside URL and carry data along (a known gap CSP can't close);
// in the desktop app Electron can refuse that navigation.
function frameAllowed(url) {
  return local(url) || url === 'about:blank' || url === 'about:srcdoc';
}
// Resize keeping the bottom-right corner (where the spirit sits) in place.
function grow(bounds, width, height) {
  return { x: bounds.x + bounds.width - width, y: bounds.y + bounds.height - height, width, height };
}
// The desktop app is the product: with a DeepSeek key present it talks to DeepSeek; an explicit WISP_BRAIN
// (or no key) keeps the user's choice / the offline demo brain. The key itself is only passed through.
// With a key and no explicit choice: everyday messages go to the cheap, fast Flash model; Pro (the planner) steps in
// when Flash fumbles, for goal planning/acceptance, or when the user starts a message with /pro.
// WISP_DESKTOP_PID tells the backend which process owns the pet and the app windows, so computer control never
// clicks or types into them (the backend runs through the venv launcher, so its parent isn't this process).
function backendEnv(env, pid = process.pid) {
  const out = { ...env, WISP_DESKTOP_PID: String(pid) };
  const explicit = out.WISP_BRAIN || out.WISP_PLANNER || out.WISP_EXECUTOR;
  if (!explicit && out.DEEPSEEK_API_KEY) {
    Object.assign(out, { WISP_BRAIN: 'deepseek', WISP_PLANNER: 'deepseek', WISP_EXECUTOR: 'deepseek' });
    out.WISP_PLANNER_MODEL ||= 'deepseek-v4-pro';
    out.WISP_EXECUTOR_MODEL ||= 'deepseek-v4-flash';
  } else if (!out.WISP_BRAIN) {
    out.WISP_BRAIN = out.DEEPSEEK_API_KEY ? 'deepseek' : 'demo';
  }
  return out;
}
module.exports = { origin, setOrigin, local, external, snap, frameAllowed, grow, backendEnv };
