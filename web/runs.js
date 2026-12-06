// Runs page: what a run did, step by step, and where it went wrong (see wisp/trace.py for the data).
//   #/runs           recent runs, with warning badges
//   #/runs/<run_id>  one run: flags, a timeline (model / tools / events), the prompt size per model call, every step
//   #/runs/wf-<id>   a workflow: its steps as a graph with the critical path, and whether splitting paid off
// Everything from the server is data: it goes in with textContent and data-no-i18n, never as HTML.

// ---------------------------------------------------------------- pure helpers (tested in tests/js/runs.test.mjs)
export function fmtMs(ms) {
  if (ms < 1000) return `${Math.round(ms)} ms`;
  const s = ms / 1000;
  return s < 60 ? `${s.toFixed(1)} s` : `${Math.floor(s / 60)} m ${Math.round(s % 60)} s`;
}

// How alarming a span is: "crit" (failed, refused, or the same call a third time), "warn" (the same call again,
// or called again after compaction cleared it), else "".
export function spanLevel(s) {
  if (s.status === "error" || s.status === "denied" || (s.repeat || 0) >= 3) return "crit";
  if ((s.repeat || 0) === 2 || s.after_clear || s.detail?.truncated || s.detail?.escalated) return "warn";
  return "";
}

// Position every span on a 0..100% axis from the run's start to its end; short spans stay visible (min width).
// Spans that overlap in time (parallel calls, or a tool calling another one inside it) go to separate rows of the
// lane, so neither hides the other.
export function timelineBars(run) {
  const t0 = run.started, total = Math.max(run.ended - run.started, 0.001);
  const ends = { model: [], tool: [] };  // per lane: where each row's last bar ends
  return run.spans.map((s) => {
    const lane = s.kind === "model" ? "model" : "tool";
    const left = Math.min(Math.max(((s.started - t0) / total) * 100, 0), 99.6);
    const width = Math.max((s.ms / 1000 / total) * 100, 0.4);
    let row = ends[lane].findIndex((end) => end <= left + 1e-9);
    if (row < 0) row = ends[lane].push(0) - 1;
    ends[lane][row] = left + width;
    return { span: s, lane, row, left, width, level: spanLevel(s) };
  });
}

// Columns by depth (a step sits right of everything it depends on), rows in creation order within a column.
// Shorten text to fit a box `units` half-width characters wide: CJK and other full-width characters count twice.
export function fitText(text, units) {
  const w = (ch) => (/[ᄀ-ᅟ⺀-꓏가-힣豈-﫿︰-﹏＀-｠￠-￦]/.test(ch) ? 2 : 1);
  const chars = [...String(text)];
  if (chars.reduce((a, c) => a + w(c), 0) <= units) return String(text);
  let used = 1, out = "";
  for (const c of chars) {
    if (used + w(c) > units) break;
    used += w(c);
    out += c;
  }
  return `${out}…`;
}

export function dagLayout(nodes, { col = 220, row = 92, pad = 16 } = {}) {
  const cols = new Map();
  const pos = {};
  for (const n of nodes) {
    const k = cols.get(n.level) || 0;
    cols.set(n.level, k + 1);
    pos[n.node_id] = { x: pad + n.level * col, y: pad + k * row };
  }
  const width = pad * 2 + (Math.max(0, ...nodes.map((n) => n.level)) + 1) * col;
  const height = pad * 2 + Math.max(1, ...cols.values()) * row;
  return { pos, width, height };
}

// How the run ended; shown above the flags so a problem on the way isn't read as the run failing.
export const OUTCOME = {
  answered: { level: "ok", icon: "✓", text: "Finished with an answer." },
  step_limit: { level: "crit", icon: "✕", text: "Stopped at the step limit; the answer may be incomplete." },
  failed: { level: "crit", icon: "✕", text: "Ended with an error." },
  stopped: { level: "crit", icon: "✕", text: "Stopped before it finished." },
  open: { level: "warn", icon: "…", text: "No answer recorded: still running, or it ended without one." },
};

export function flagText(f) {
  switch (f.kind) {
    case "repeat": return `${f.name} was called ${f.n} times with the same arguments`;
    case "step_limit": return `Reached the step limit (${f.n})`;
    case "escalation": return `Step ${f.step}: handed to the planner (${f.reason || "escalation"})`;
    case "error": return `Step ${f.step}: ${f.name} failed` + (f.recovered_step ? `, then worked at step ${f.recovered_step}` : "");
    case "denied": return `Step ${f.step}: ${f.name} was refused` + (f.recovered_step ? `, then worked at step ${f.recovered_step}` : "");
    case "review": return `Step ${f.step}: the result review sent the answer back (${f.reason || "no reason given"})`;
    case "acceptance": return `Step ${f.step}: the acceptance check said the goal isn't done (${f.reason || "no reason given"})`;
    case "truncated": return `Step ${f.step}: ${f.name}'s result was cut`;
    case "after_clear": return `${f.n} call(s) repeated after compaction cleared their earlier result`;
    default: return f.text || f.kind;
  }
}

// ---------------------------------------------------------------- DOM
function h(tag, attrs = {}, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v === undefined || v === null || v === false) continue;
    if (k === "class") el.className = v;
    else if (k === "data") Object.assign(el.dataset, v);
    else if (k === "style") el.style.cssText = v;
    else if (k.startsWith("on")) el[k] = v;
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const c of kids.flat()) if (c !== null && c !== undefined && c !== false) el.append(c);
  return el;
}
const data = (tag, text, attrs = {}) => h(tag, { ...attrs, "data-no-i18n": true }, String(text ?? ""));
const SVG = "http://www.w3.org/2000/svg";
function s(tag, attrs = {}) {
  const el = document.createElementNS(SVG, tag);
  for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, v);
  return el;
}
const when = (ts) => new Date(ts * 1000).toLocaleString();
const ICON = { crit: "✕", warn: "⚠" };

// One tooltip for the page, filled on hover / focus, so every mark explains itself.
function tooltip(root) {
  const tip = h("div", { class: "rt-tip", role: "tooltip", hidden: true, "data-no-i18n": true });
  root.append(tip);
  return {
    show(ev, lines) {
      tip.replaceChildren(...lines.map((l, i) => h(i ? "div" : "b", {}, l)));
      tip.hidden = false;
      const box = root.getBoundingClientRect();
      const r = (ev.currentTarget || ev.target).getBoundingClientRect();
      tip.style.left = `${Math.min(r.left - box.left, box.width - 320)}px`;
      tip.style.top = `${r.bottom - box.top + 6}px`;
    },
    hide() { tip.hidden = true; },
  };
}

function spanLines(sp) {
  const lines = [`${sp.kind === "model" ? "Model" : "Tool"} · ${sp.name} · step ${sp.step} · ${fmtMs(sp.ms)} · ${sp.status}`];
  if (sp.repeat > 1) lines.push(`same call, time ${sp.repeat}${sp.after_clear ? " (after compaction cleared it)" : ""}`);
  if (sp.kind === "model") {
    lines.push(`prompt ${sp.prompt_tokens} tokens (cached ${sp.cached_tokens}), reply ${sp.completion_tokens}`);
    if (sp.detail?.reason) lines.push(`why: ${sp.detail.reason}`);
  }
  if (sp.input) lines.push(`in: ${sp.input.slice(0, 200)}`);
  if (sp.output) lines.push(`out: ${sp.output.slice(0, 200)}`);
  return lines;
}

// ---------------------------------------------------------------- list
async function viewList(root, GET) {
  root.append(h("div", { class: "page-head" }, h("div", {}, h("h1", {}, "Runs"),
    h("p", {}, "Each run step by step: what the model decided, which tools it called, and where it repeated itself or was stopped. Kept for 30 days."))));
  const list = await GET("/api/runs?limit=60").catch(() => []);
  if (!root.isConnected) return;
  if (!list.length) return root.append(h("div", { class: "empty" }, "No runs recorded yet. Send a message and come back."));
  const ul = h("ul", { class: "rt-list" });
  for (const r of list) {
    const badges = [];
    if (r.max_repeat >= 2) badges.push(h("span", { class: `rt-badge ${r.max_repeat >= 3 ? "crit" : "warn"}` }, `${ICON[r.max_repeat >= 3 ? "crit" : "warn"]} repeated calls`));
    if (r.errors) badges.push(h("span", { class: "rt-badge crit" }, "✕ errors"));
    if (r.denied) badges.push(h("span", { class: "rt-badge warn" }, "⚠ refused"));
    if (r.truncated) badges.push(h("span", { class: "rt-badge warn" }, "⚠ cut results"));
    if (r.escalations) badges.push(h("span", { class: "rt-badge" }, "planner stepped in"));
    ul.append(h("li", {}, h("a", { href: `#/runs/${encodeURIComponent(r.run_id)}` },
      data("b", r.origin.label),
      h("span", { class: "faint" }, " · ", data("span", when(r.started)), " · ",
        h("span", {}, `${r.steps} steps, ${r.model_calls} model / ${r.tool_calls} tool calls, ${r.tokens} tokens, ${fmtMs((r.ended - r.started) * 1000)}`)),
      " ", ...badges)));
  }
  root.append(ul);
}

// ---------------------------------------------------------------- one run
function contextChart(run, tip) {
  const pts = run.curve;
  const W = 640, H = 180, L = 52, R = 90, T = 12, B = 26;
  const svg = s("svg", { viewBox: `0 0 ${W} ${H}`, class: "rt-chart", role: "img",
    "aria-label": "Prompt size per model call, with the part served from cache" });
  if (!pts.length) return svg;
  const max = Math.max(...pts.map((p) => p.prompt), 1);
  const x = (i) => L + (pts.length === 1 ? (W - L - R) / 2 : (i / (pts.length - 1)) * (W - L - R));
  const y = (v) => T + (1 - v / max) * (H - T - B);
  for (const f of [0, 0.5, 1]) {  // recessive grid with three ticks
    svg.append(s("line", { x1: L, x2: W - R, y1: y(max * f), y2: y(max * f), class: "rt-grid" }));
    const t = s("text", { x: L - 6, y: y(max * f) + 4, class: "rt-axis", "text-anchor": "end" });
    t.textContent = Math.round(max * f).toLocaleString();
    svg.append(t);
  }
  run.compacts.forEach((ts) => {  // compaction points: the prompt should drop right after
    const i = pts.findIndex((p) => p.t >= ts);
    if (i < 0) return;
    svg.append(s("line", { x1: x(i) - 4, x2: x(i) - 4, y1: T, y2: H - B, class: "rt-compact" }));
  });
  for (const [key, cls, label] of [["prompt", "rt-line model", "prompt"], ["cached", "rt-line tool", "cached"]]) {
    svg.append(s("polyline", { points: pts.map((p, i) => `${x(i)},${y(p[key])}`).join(" "), class: cls }));
    const last = pts[pts.length - 1];
    const t = s("text", { x: x(pts.length - 1) + 8, y: y(last[key]) + 4, class: "rt-axis" });
    t.textContent = label;  // direct label at the line end
    svg.append(t);
  }
  pts.forEach((p, i) => {  // hover targets wider than the marks
    const dot = s("circle", { cx: x(i), cy: y(p.prompt), r: 4, class: "rt-dot" });
    const hit = s("rect", { x: x(i) - 10, y: T, width: 20, height: H - T - B, class: "rt-hit", tabindex: 0 });
    const show = (ev) => tip.show(ev, [`model call ${i + 1} · ${p.name} · step ${p.step}`, `prompt ${p.prompt} tokens`, `cached ${p.cached} tokens`]);
    hit.addEventListener("mouseenter", show); hit.addEventListener("focus", show);
    hit.addEventListener("mouseleave", () => tip.hide()); hit.addEventListener("blur", () => tip.hide());
    svg.append(dot, hit);
  });
  return svg;
}

const ROW = 20;  // px between rows of overlapping bars in one lane

function timeline(run, tip, select) {
  const box = h("div", { class: "rt-timeline", role: "group", "aria-label": "Timeline" });
  const lanes = { model: h("div", { class: "rt-track" }), tool: h("div", { class: "rt-track" }), event: h("div", { class: "rt-track" }) };
  const bars = timelineBars(run);
  for (const lane of ["model", "tool"]) {
    const rows = 1 + Math.max(0, ...bars.filter((b) => b.lane === lane).map((b) => b.row));
    lanes[lane].style.height = `${22 + (rows - 1) * ROW}px`;
  }
  for (const b of bars) {
    const bar = h("button", { class: `rt-bar ${b.lane} ${b.level}`, style: `left:${b.left}%;width:${b.width}%;top:${2 + b.row * ROW}px`,
      "aria-label": `${b.span.name}, step ${b.span.step}, ${b.span.status}`, "data-no-i18n": true },
      b.level ? ICON[b.level] : "");
    const show = (ev) => tip.show(ev, spanLines(b.span));
    bar.addEventListener("mouseenter", show); bar.addEventListener("focus", show);
    bar.addEventListener("mouseleave", () => tip.hide()); bar.addEventListener("blur", () => tip.hide());
    bar.onclick = () => select(b.span.id);
    lanes[b.lane].append(bar);
  }
  const total = Math.max(run.ended - run.started, 0.001);
  for (const e of run.events) {
    const left = Math.min(Math.max(((e.ts - run.started) / total) * 100, 0), 99.4);
    const m = h("span", { class: `rt-event ev-${e.kind}`, style: `left:${left}%`, tabindex: 0, "aria-label": e.summary, "data-no-i18n": true });
    const show = (ev) => tip.show(ev, [e.kind, e.summary]);
    m.addEventListener("mouseenter", show); m.addEventListener("focus", show);
    m.addEventListener("mouseleave", () => tip.hide()); m.addEventListener("blur", () => tip.hide());
    lanes.event.append(m);
  }
  for (const [k, label] of [["model", "Model"], ["tool", "Tools"], ["event", "Events"]]) {
    box.append(h("div", { class: "rt-lane" }, h("span", { class: "rt-lane-name" }, label), lanes[k]));
  }
  box.append(h("div", { class: "rt-scale faint" }, h("span", {}, "0 s"), data("span", fmtMs(total * 1000))));
  return box;
}

function stepTable(run, selected) {
  const tbody = h("tbody");
  for (const sp of run.spans) {
    const lvl = spanLevel(sp);
    const tr = h("tr", { class: `${lvl} ${sp.id === selected ? "on" : ""}`, id: `span-${sp.id}` },
      data("td", sp.step), h("td", {}, sp.kind === "model" ? "Model" : "Tool"),
      data("td", sp.name + (sp.repeat > 1 ? ` ×${sp.repeat}` : "")),
      data("td", fmtMs(sp.ms)),
      data("td", sp.kind === "model" ? `${sp.prompt_tokens} / ${sp.cached_tokens} / ${sp.completion_tokens}` : ""),
      data("td", (lvl ? `${ICON[lvl]} ` : "") + sp.status + (sp.after_clear ? " · after clear" : "") + (sp.detail?.truncated ? " · cut" : "")),
      h("td", {}, h("details", {}, data("summary", (sp.input || sp.output || "").slice(0, 80)),
        data("div", `in: ${sp.input}`, { class: "rt-pre" }), data("div", `out: ${sp.output}`, { class: "rt-pre" }))));
    tbody.append(tr);
  }
  return h("table", { class: "rt-table" },
    h("thead", {}, h("tr", {}, ...["Step", "Kind", "Name", "Time", "Prompt / cached / reply tokens", "Outcome", "Details"].map((t) => h("th", {}, t)))),
    tbody);
}

async function viewRun(root, GET, runId) {
  const run = await GET(`/api/runs/${encodeURIComponent(runId)}`).catch(() => null);
  if (!root.isConnected) return;
  root.append(h("p", {}, h("a", { href: "#/runs" }, "← All runs")));
  if (!run) return root.append(h("div", { class: "empty" }, "This run isn't recorded (runs are kept for 30 days)."));
  const o = run.origin;
  root.append(h("div", { class: "page-head" }, h("div", {}, data("h1", o.label),
    h("p", {}, data("span", `${when(run.started)} · `), h("span", {}, `${run.steps} / ${run.max_steps} steps`),
      data("span", ` · ${fmtMs((run.ended - run.started) * 1000)} · ${run.run_id}`),
      o.kind === "workflow" ? h("span", {}, " · ", h("a", { href: `#/runs/wf-${o.workflow_id}` }, "Workflow graph")) : "",
      o.kind === "chat" ? h("span", {}, " · ", h("a", { href: `#/chat/${o.thread_id}` }, "Open the chat")) : ""))));
  const end = OUTCOME[run.outcome] || OUTCOME.open;
  root.append(h("p", { class: `rt-outcome ${end.level}` }, `${end.icon} `, h("span", {}, end.text),
    run.outcome === "answered" && run.flags.length ? h("span", { class: "faint" }, " ", "The items below happened along the way.") : ""));
  const flags = h("ul", { class: "rt-flags" });
  for (const f of run.flags) {
    const fine = f.recovered_step || f.kind === "review" || f.kind === "acceptance";  // already dealt with in the run
    flags.append(h("li", { class: f.level === "red" ? "crit" : fine ? "note" : "warn" }, `${f.level === "red" ? "✕" : fine ? "↻" : "⚠"} `, h("span", {}, flagText(f))));
  }
  if (!run.flags.length) flags.append(h("li", { class: "ok" }, "✓ No repeated calls, errors, refusals or cut results."));
  root.append(h("section", {}, h("h2", {}, "What to look at"), flags));
  const tip = tooltip(root);
  let selected = null;
  const tableBox = h("div");
  const select = (id) => {
    selected = id;
    tableBox.replaceChildren(stepTable(run, selected));
    document.getElementById(`span-${id}`)?.scrollIntoView({ block: "center" });
  };
  root.append(h("section", {}, h("h2", {}, "Timeline"),
    h("div", { class: "rt-legend faint" }, key("model", "Model call"), key("tool", "Tool call"),
      h("span", {}, "⚠ same call again, or a result cut · ✕ third identical call, failed or refused · ◆ event (compaction, refusal, review…)")),
    timeline(run, tip, select)));
  root.append(h("section", {}, h("h2", {}, "Prompt size per model call"),
    h("div", { class: "rt-legend faint" }, key("model", "prompt tokens"), key("tool", "served from cache · dashed line: compaction")),
    contextChart(run, tip)));
  tableBox.append(stepTable(run, selected));
  root.append(h("section", {}, h("h2", {}, "Every step"), tableBox));
}

// ---------------------------------------------------------------- a workflow
async function viewWorkflow(root, GET, wid) {
  const t = await GET(`/api/workflows/${Number(wid)}/trace`).catch(() => null);
  if (!root.isConnected) return;
  root.append(h("p", {}, h("a", { href: "#/workflows" }, "← Workflows"), " · ", h("a", { href: "#/runs" }, "All runs")));
  if (!t) return root.append(h("div", { class: "empty" }, "No such workflow."));
  const m = t.metrics;
  root.append(h("div", { class: "page-head" }, h("div", {}, data("h1", t.workflow.title),
    h("p", {}, data("span", `${m.steps} steps · ${t.workflow.status}`)))));
  const stats = h("dl", { class: "rt-stats" });
  for (const [label, value, hint] of [
    ["Parallelism", m.parallelism ?? "–", "all step time ÷ critical path; near 1 means the split ran in series"],
    ["Critical path", `${m.critical_seconds} s`, "the longest chain of dependent steps"],
    ["Wall time", `${m.wall_seconds} s`, "first step start to last step end"],
    ["Overhead", m.overhead_seconds === null ? "–" : `${m.overhead_seconds} s`, "wall time − critical path: waiting and scheduling"],
    ["Tokens", m.tokens, "all steps together"],
  ]) stats.append(h("div", {}, h("dt", {}, label), data("dd", value), h("dd", { class: "faint" }, hint)));
  root.append(stats);
  const { pos, width, height } = dagLayout(t.nodes);
  const svg = s("svg", { viewBox: `0 0 ${width} ${height}`, class: "rt-dag", role: "img", "aria-label": "Workflow steps and dependencies" });
  const BW = 180, BH = 64;
  for (const n of t.nodes) for (const d of n.depends_on) {
    if (!pos[d]) continue;
    const crit = n.critical && t.nodes.find((x) => x.node_id === d)?.critical;
    svg.append(s("line", { x1: pos[d].x + BW, y1: pos[d].y + BH / 2, x2: pos[n.node_id].x, y2: pos[n.node_id].y + BH / 2, class: `rt-edge ${crit ? "crit-path" : ""}` }));
  }
  for (const n of t.nodes) {
    const g = s("g", { class: `rt-node ${n.status} ${n.critical ? "crit-path" : ""}`, tabindex: 0, role: "link",
      "aria-label": `${n.node_id}: ${n.status}, ${n.seconds} seconds` });
    g.append(s("rect", { x: pos[n.node_id].x, y: pos[n.node_id].y, width: BW, height: BH, rx: 8 }));
    const full = s("title");
    full.textContent = n.task;
    g.append(full);
    const lines = [fitText(`${n.node_id}${n.critical ? " ★" : ""}`, 22), `${n.status} · ${n.seconds} s · ${n.tokens} tok`, fitText(n.task, 26)];
    lines.forEach((text, i) => {
      const tx = s("text", { x: pos[n.node_id].x + 10, y: pos[n.node_id].y + 20 + i * 17, class: i ? "rt-axis" : "rt-node-title" });
      tx.textContent = text;
      g.append(tx);
    });
    if (n.run_id) {
      const go = () => { location.hash = `#/runs/${encodeURIComponent(n.run_id)}`; };
      g.addEventListener("click", go);
      g.addEventListener("keydown", (e) => { if (e.key === "Enter") go(); });
    }
    svg.append(g);
  }
  root.append(h("section", {}, h("h2", {}, "Steps"),
    h("p", { class: "faint" }, "★ and the thick line: the critical path. Click a step to see its own run."),
    h("div", { class: "rt-dag-box", "data-no-i18n": true }, svg)));
}

// A swatch and its label stay on one line when the legend wraps.
const key = (kind, label) => h("span", { class: "rt-item" }, h("span", { class: `rt-key ${kind}` }), label);

export async function viewRuns(view, GET, arg) {
  const root = h("div", { class: "page runs" });
  view.onclick = null; view.onchange = null;
  view.replaceChildren(root);
  if (!arg) return viewList(root, GET);
  if (arg.startsWith("wf-")) return viewWorkflow(root, GET, arg.slice(3));
  return viewRun(root, GET, decodeURIComponent(arg));
}
