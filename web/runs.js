// Runs page: what the agent did, drawn as a flow (see wisp/trace.py for the data).
//   #/runs           recent runs, with warning badges
//   #/runs/<run_id>  one run, top to bottom: the request, every step (who thought, what it decided, which tools it
//                    called and how they went), the sub-agents it sent out, and how it ended. The first step where
//                    something went off course is marked; click a step or a call to see its input and result.
//   #/runs/wf-<id>   a workflow: its sub-agents as a graph, with the critical path
// Everything from the server is data: it goes in with textContent and data-no-i18n, never as HTML.

// ---------------------------------------------------------------- pure helpers (tested in tests/js/runs.test.mjs)
export function fmtMs(ms) {
  if (ms < 1000) return `${Math.round(ms)} ms`;
  const s = ms / 1000;
  return s < 60 ? `${s.toFixed(1)} s` : `${Math.floor(s / 60)} m ${Math.round(s % 60)} s`;
}

// How alarming a call is: "crit" (failed, refused, or the same call a third time), "warn" (the same call again,
// called again after compaction cleared it, or its result was cut), else "".
// A cut result the model then read on past (same url/path with start=, see trace.read_on) is the clip doing its job.
export function spanLevel(s) {
  if (s.status === "error" || s.status === "denied" || (s.repeat || 0) >= 3) return "crit";
  if ((s.repeat || 0) === 2 || s.after_clear || (s.detail?.truncated && !s.read_on_step)) return "warn";
  return "";
}

const VERDICT = /^\s*(ACCEPT|REJECT)\b\s*:?\s*/;

// Every model call is a step; the tool calls after it are what it decided to do. A call the model didn't ask for
// (a tool calling another one inside it, like weather → web_fetch) goes under the call it happened in.
export function buildFlow(spans) {
  const steps = [];
  for (const sp of spans) {
    if (sp.kind === "model") {
      const d = sp.detail || {};
      const out = sp.output || "";
      const v = VERDICT.exec(out);
      const asked = out.startsWith("→") ? out.slice(1).split(",").map((x) => x.trim()).filter(Boolean) : [];
      steps.push({
        span: sp, asked, left: [...asked], calls: [],
        role: d.reason === "result review" ? "review" : d.reason === "acceptance check" ? "acceptance" : sp.name,
        escalated: Boolean(d.escalated), reason: d.reason || "", said: d.said || "",
        verdict: v ? v[1].toLowerCase() : null, verdictReason: v ? out.slice(v[0].length).trim() : "",
        answer: !asked.length && !v ? out : "",
      });
      continue;
    }
    if (!steps.length) steps.push({ span: null, role: "tools", asked: [], left: [], calls: [] });
    const step = steps[steps.length - 1];
    const call = { span: sp, inner: [] };
    const i = step.left.indexOf(sp.name);
    if (i >= 0 || !step.calls.length) {
      if (i >= 0) step.left.splice(i, 1);
      step.calls.push(call);
    } else {
      const t = sp.started;
      const host = [...step.calls].reverse().find((c) => t >= c.span.started - 1e-6 && t <= c.span.started + c.span.ms / 1000 + 1e-6);
      (host || step.calls[step.calls.length - 1]).inner.push(call);
    }
  }
  for (const st of steps) delete st.left;
  return steps;
}

// A step went off course when one of its calls failed, was refused, repeated or cut, the planner had to take over,
// or the review sent the answer back. The first such step is where to start reading.
// cuts=false leaves out cut results: the model was told about the cut and chose whether to read on, so a cut alone
// is not where a run went off course (it still shows on the call itself).
export function stepLevel(step, cuts = true) {
  const spans = step.calls.flatMap((c) => [c, ...c.inner]).map((c) => c.span);
  const levels = spans.map((sp) => spanLevel(cuts || !sp.detail?.truncated ? sp : { ...sp, detail: { ...sp.detail, truncated: false } }));
  if (step.verdict === "reject" || step.escalated) levels.push("warn");
  return levels.includes("crit") ? "crit" : levels.includes("warn") ? "warn" : "";
}

export const firstProblem = (steps) => steps.findIndex((st) => stepLevel(st, false) !== "");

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

// Columns by depth (a step sits right of everything it depends on), rows in creation order within a column.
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

// How the run ended, so a problem on the way isn't read as the run failing.
export const OUTCOME = {
  answered: { level: "ok", icon: "✓", text: "Finished with an answer." },
  step_limit: { level: "crit", icon: "✕", text: "Stopped at the step limit; the answer may be incomplete." },
  failed: { level: "crit", icon: "✕", text: "Ended with an error." },
  stopped: { level: "crit", icon: "✕", text: "Stopped before it finished." },
  open: { level: "warn", icon: "…", text: "No answer recorded: still running, or it ended without one." },
};

const WHO = { executor: "Executor", planner: "Planner", single: "Model", review: "Result review",
  acceptance: "Acceptance check", tools: "Tools" };

// ---------------------------------------------------------------- DOM
function h(tag, attrs = {}, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v === undefined || v === null || v === false) continue;
    if (k === "class") el.className = v;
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
const ICON = { crit: "✕", warn: "⚠", "": "✓" };

// A header that opens a details box below it: the input and the result, for whoever wants the specifics.
function expandable(head, rows) {
  const box = h("dl", { class: "fl-detail", hidden: true });
  for (const [label, value] of rows) if (value) box.append(h("dt", {}, label), data("dd", value));
  head.setAttribute("aria-expanded", "false");
  head.onclick = () => {
    box.hidden = !box.hidden;
    head.setAttribute("aria-expanded", String(!box.hidden));
  };
  return [head, box];
}

// ---------------------------------------------------------------- list
async function viewList(root, GET) {
  root.append(h("div", { class: "page-head" }, h("div", {}, h("h1", {}, "Runs"),
    h("p", {}, "How the agent worked through each request, step by step, and where it went off course. Kept for 30 days."))));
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

// ---------------------------------------------------------------- one run, as a flow
function callNote(sp) {
  if (sp.status === "error") return "failed";
  if (sp.status === "denied") return "refused";
  if (sp.repeat >= 2) return `same call, time ${sp.repeat}`;
  if (sp.after_clear) return "read again after compaction";
  if (sp.detail?.truncated) return sp.read_on_step ? `result cut, read on at step ${sp.read_on_step}` : "result cut";
  return "";
}

function callItem(c, inner = false) {
  const sp = c.span;
  const lvl = spanLevel(sp);
  const note = callNote(sp);
  const head = h("button", { class: `fl-call ${lvl}`, type: "button" },
    h("span", { class: "fl-icon", "aria-hidden": "true" }, ICON[lvl]), data("span", sp.name, { class: "name" }),
    data("span", fitText(sp.input || "", 90), { class: "arg" }),
    inner ? h("span", { class: "fl-tag" }, "inside") : "",
    note ? h("span", { class: "st" }, note) : "");
  const li = h("li", {}, ...expandable(head, [["Input", sp.input], ["Result", sp.output], ["Time", fmtMs(sp.ms)]]));
  if (c.inner.length) li.append(h("ul", { class: "fl-calls" }, ...c.inner.map((x) => callItem(x, true))));
  return li;
}

// The sub-agents a workflow_create call sent out, each linking to its own run.
function subAgents(sp, GET) {
  const m = /Started workflow #(\d+)/.exec(sp.output || "");
  if (!m) return null;
  const box = h("div", { class: "fl-subs-box" });
  GET(`/api/workflows/${m[1]}/trace`).then((t) => {
    if (!t) return;
    const cards = t.nodes.map((n) => {
      const icon = n.status === "done" ? "✓" : n.status === "failed" || n.status === "skipped" ? "✕" : "…";
      const kids = [h("b", {}, `${icon} `, data("span", n.node_id)), data("span", ` · ${n.seconds} s`, { class: "faint" }),
        data("div", fitText(n.task, 40), { class: "faint" })];
      return n.run_id ? h("a", { class: `fl-sub ${n.status}`, href: `#/runs/${encodeURIComponent(n.run_id)}` }, ...kids)
        : h("div", { class: `fl-sub ${n.status}` }, ...kids);
    });
    box.append(h("div", { class: "fl-subs-head" }, h("span", {}, `Sent out ${t.nodes.length} sub-agents`), " · ",
      h("a", { href: `#/runs/wf-${m[1]}` }, "See the graph")), h("div", { class: "fl-subs" }, ...cards));
  }).catch(() => {});
  return box;
}

function stepItem(st, n, problem, GET) {
  const sp = st.span;
  const lvl = stepLevel(st);
  const what = [];
  if (st.verdict === "accept") what.push(h("span", { class: "fl-ok" }, "✓ Approved the answer"));
  else if (st.verdict === "reject") what.push(h("span", {}, "✕ Sent the answer back"), data("span", `: ${st.verdictReason}`));
  else if (st.answer) what.push(h("span", {}, "Answered"), data("span", `: ${fitText(st.answer, 110)}`));
  else if (st.asked.length) what.push(h("span", {}, "Called"), data("span", ` ${st.asked.join(", ")}`));
  const head = h("button", { class: "fl-head", type: "button" },
    h("span", { class: "fl-who" }, WHO[st.role] || st.role),
    st.escalated ? h("span", { class: "fl-tag" }, h("span", {}, "took over"), data("span", `: ${st.reason}`)) : "",
    h("span", { class: "fl-what" }, ...what),
    sp ? data("span", fmtMs(sp.ms), { class: "fl-time" }) : "");
  const card = h("div", { class: "fl-card" },
    problem ? h("div", { class: "fl-mark" }, "⚠ Problems start here") : "",
    ...(sp ? expandable(head, [["What it read last", sp.input], ["What it wrote", sp.output], ["Time", fmtMs(sp.ms)]]) : [head]),
    st.said ? data("p", `“${fitText(st.said, 240)}”`, { class: "fl-said" }) : "");
  if (st.calls.length) {
    card.append(h("ul", { class: "fl-calls" }, ...st.calls.map((c) => callItem(c))));
    for (const c of st.calls) if (c.span.name === "workflow_create") card.append(subAgents(c.span, GET) || "");
  }
  const cls = ["executor", "single", "tools"].includes(st.role) ? "self" : "check";
  // The dot shows the agent's own step number (as in "5 / 12 steps"); a check shares the number of what it checked.
  return h("li", { class: `fl-step ${cls} ${lvl} ${problem ? "problem" : ""}`, id: `flow-${n}` },
    data("span", String(sp ? sp.step : ""), { class: "fl-dot" }), card);
}

async function viewRun(root, GET, runId) {
  const run = await GET(`/api/runs/${encodeURIComponent(runId)}`).catch(() => null);
  if (!root.isConnected) return;
  root.append(h("p", {}, h("a", { href: "#/runs" }, "← All runs")));
  if (!run) return root.append(h("div", { class: "empty" }, "This run isn't recorded (runs are kept for 30 days)."));
  const o = run.origin;
  const steps = buildFlow(run.spans);
  const first = firstProblem(steps);
  const end = OUTCOME[run.outcome] || OUTCOME.open;
  root.append(h("div", { class: "page-head" }, h("div", {}, data("h1", o.label),
    h("p", {}, data("span", `${when(run.started)} · `), h("span", {}, `${run.steps} / ${run.max_steps} steps`),
      data("span", ` · ${fmtMs((run.ended - run.started) * 1000)}`),
      o.kind === "workflow" ? h("span", {}, " · ", h("span", {}, "A sub-agent of a workflow"), " · ",
        h("a", { href: `#/runs/wf-${o.workflow_id}` }, "Workflow graph")) : "",
      o.kind === "chat" ? h("span", {}, " · ", h("a", { href: `#/chat/${o.thread_id}` }, "Open the chat")) : ""))));
  root.append(h("p", { class: `rt-outcome ${end.level}` }, `${end.icon} `, h("span", {}, end.text),
    first >= 0 ? h("span", { class: "rt-jump" }, " · ", h("a", { href: `#/runs/${encodeURIComponent(runId)}`,
      onclick: (e) => { e.preventDefault(); root.querySelector(`#flow-${first + 1}`)?.scrollIntoView({ block: "center" }); } },
    `First trouble at step ${steps[first].span?.step ?? first + 1}`)) : ""));
  root.append(h("p", { class: "faint" }, "Click a step or a call to see the command, URL or result."));
  const flow = h("ol", { class: "fl" });
  const request = o.task || steps.find((st) => st.span)?.span.input || "";
  flow.append(h("li", { class: "fl-step start" }, h("span", { class: "fl-dot", "aria-hidden": "true" }, "▶"),
    h("div", { class: "fl-card" }, h("span", { class: "fl-who" }, "Request"), data("p", fitText(request, 300), { class: "fl-said plain" }))));
  steps.forEach((st, i) => flow.append(stepItem(st, i + 1, i === first, GET)));
  flow.append(h("li", { class: `fl-step end ${end.level}` }, h("span", { class: "fl-dot", "aria-hidden": "true" }, end.icon),
    h("div", { class: "fl-card" }, h("span", { class: "fl-who" }, end.text))));
  root.append(flow);
}

// ---------------------------------------------------------------- a workflow
async function viewWorkflow(root, GET, wid) {
  const t = await GET(`/api/workflows/${Number(wid)}/trace`).catch(() => null);
  if (!root.isConnected) return;
  root.append(h("p", {}, h("a", { href: "#/workflows" }, "← Workflows"), " · ", h("a", { href: "#/runs" }, "All runs")));
  if (!t) return root.append(h("div", { class: "empty" }, "No such workflow."));
  const m = t.metrics;
  root.append(h("div", { class: "page-head" }, h("div", {}, data("h1", t.workflow.title),
    h("p", {}, h("span", {}, `${m.steps} sub-agents`), data("span", ` · ${t.workflow.status} · ${m.wall_seconds} s · ${m.tokens} tokens`)))));
  if (m.parallelism) {
    root.append(h("p", { class: "faint" }, h("span", {}, `Parallelism ${m.parallelism}`), data("span", ` · `),
      h("span", {}, `critical path ${m.critical_seconds} s`)));
  }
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
    const lines = [fitText(`${n.node_id}${n.critical ? " ★" : ""}`, 22), `${n.status} · ${n.seconds} s`, fitText(n.task, 26)];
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
  root.append(h("section", {}, h("p", { class: "faint" }, "★ and the thick line: the longest chain. Click a sub-agent to see how it worked."),
    h("div", { class: "rt-dag-box", "data-no-i18n": true }, svg)));
}

export async function viewRuns(view, GET, arg) {
  const root = h("div", { class: "page runs" });
  view.onclick = null; view.onchange = null;
  view.replaceChildren(root);
  if (!arg) return viewList(root, GET);
  if (arg.startsWith("wf-")) return viewWorkflow(root, GET, arg.slice(3));
  return viewRun(root, GET, decodeURIComponent(arg));
}
