// Wisp web client — vanilla ES module, no build step.
import { setLang } from "./i18n.js";
import { t as tr } from "./i18n.js";  // for text that isn't in the page (confirm dialogs)
import { defaultScope, describe, headline, scopeLabel } from "./approval-text.js";
import { md } from "./markdown.js";
import { hydrateWorkflowCard as refreshWorkflowCard } from "./workflow-card.js";
import { viewRuns } from "./runs.js";
import { openBrowserSite } from './browser-site-card.js';
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

async function api(method, url, body) {
  // X-Wisp marks the request as coming from this app (cross-site pages can't set it without CORS).
  const headers = { "X-Wisp": "1", ...(body ? { "Content-Type": "application/json" } : {}) };
  const r = await fetch(url, { method, headers, body: body ? JSON.stringify(body) : undefined });
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(data.detail || `${r.status} ${r.statusText}`);
  return data;
}
const GET = (u) => api("GET", u);
const POST = (u, b = {}) => api("POST", u, b);

const S = { state: null, profile: null, approvals: {}, view: "chat", threadId: null, drawerTab: "activity", scopeLabels: {} };
const SCOPE_LABELS = { once: "Allow once", run: "Allow for this conversation turn", task: "Allow for this task", goal: "Allow for this goal", hour: "Allow for 1 hour", always: "Always allow" };
const CONNECTOR_LABEL = { mail: "Mail", calendar: "Calendar", shop: "Shopping", web: "Web browsing", self: "Agent memory & tasks", screen: "Screen", computer: "Computer control", files: "Local files" };
const CLASS_LABEL = { read: "read", write: "write", egress: "network", purchase: "purchase" };

function toast(text) {
  const t = $("#toast");
  t.textContent = text; t.hidden = false;
  clearTimeout(toast._t); toast._t = setTimeout(() => (t.hidden = true), 2600);
}
function ago(ts) {
  const s = Date.now() / 1000 - ts;
  if (s < 60) return "now";
  if (s < 3600) return `${Math.floor(s / 60)}m`;
  if (s < 86400) return `${Math.floor(s / 3600)}h`;
  return `${Math.floor(s / 86400)}d`;
}
// "just now" / "5m ago" as one phrase, so it reads (and translates) correctly; was "now ago".
const agoText = (ts) => { const a = ago(ts); return a === "now" ? "just now" : `${a} ago`; };
function until(ts) {
  const s = ts - Date.now() / 1000;
  if (s <= 60) return "any moment";
  if (s < 3600) return `in ${Math.round(s / 60)} min`;
  if (s < 86400) return `in ${Math.round(s / 3600)} h`;
  return `in ${Math.round(s / 86400)} days`;
}
function every(min) {
  if (min % 10080 === 0) return min === 10080 ? "every week" : `every ${min / 10080} weeks`;
  if (min % 1440 === 0) return min === 1440 ? "every day" : `every ${min / 1440} days`;
  if (min % 60 === 0) return min === 60 ? "every hour" : `every ${min / 60} hours`;
  return `every ${min} min`;
}

// ------------------------------------------------------------------ identity / shell
function applyProfile(p) {
  S.profile = p;
  document.documentElement.style.setProperty("--agent", p.color || "#5b4bff");
  const face = $("#orb-face");
  face.replaceChildren();
  if (p.avatar_id) {
    const img = document.createElement("img"); img.src = `/api/avatars/${Number(p.avatar_id)}/image`; img.alt = "";
    face.append(img);
  } else face.textContent = p.avatar;
  $("#me-name").textContent = p.name;
  document.title = p.name;
  setLang(p.language);
}
// Settings: the live avatar and its candidates. Drawing a new one is a chat message, like the rest of the agent.
async function avatarGallery(box) {
  const list = await api("GET", "/api/avatars");
  const live = list.find((a) => a.active);
  box.innerHTML = `<div class="row wrap">${live ? "" : `<span class="orb small"><span>${esc(S.profile.avatar)}</span></span><span class="faint">Using the emoji</span>`}
      ${list.map((a) => `<figure class="${a.active ? "on" : ""}" data-avatar="${a.id}"><img src="${esc(a.url)}" alt=""><figcaption>
        ${a.active ? `<span class="faint">In use</span>` : `<button type="button" data-av="use">Use</button><button type="button" class="link danger" data-av="del" aria-label="Delete avatar #${a.id}">✕</button>`}
      </figcaption></figure>`).join("")}</div>
    <div class="row"><button type="button" class="ghost" data-av="draw">Change avatar…</button>
      <label class="ghost upload">Upload picture<input type="file" accept="image/png,image/jpeg,image/webp,image/gif" hidden data-av="upload"></label>
      ${live ? `<button type="button" class="link" data-av="emoji">Use the emoji instead</button>` : ""}</div>`;
  box.onclick = async (e) => {
    const b = e.target.closest("[data-av]");
    if (!b || b.dataset.av === "upload") return;
    const id = b.closest("[data-avatar]")?.dataset.avatar;
    try {
      if (b.dataset.av === "draw") {
        S.draft = S.profile.language === "zh" ? "把你的头像换成：" : "Change your avatar to ";
        location.hash = "#/chat"; return;
      }
      if (b.dataset.av === "use") applyProfile(await POST(`/api/avatars/${Number(id)}/activate`));
      if (b.dataset.av === "emoji") applyProfile(await POST("/api/avatars/reset"));
      if (b.dataset.av === "del") await api("DELETE", `/api/avatars/${Number(id)}`);
      await avatarGallery(box);
    } catch (err) { toast(err.message); }
  };
  box.onchange = async (e) => {
    const file = e.target.files?.[0];
    if (!file) return;
    if (file.size > 512 * 1024) return toast("Pictures must be 512 KB or smaller");
    const data = await new Promise((ok) => { const r = new FileReader(); r.onload = () => ok(String(r.result).split(",")[1]); r.readAsDataURL(file); });
    try { await POST("/api/avatars/upload", { data }); await avatarGallery(box); } catch (err) { toast(err.message); }
  };
}
function setStatus(text, busy) {
  $("#me-status").textContent = text === "Idle" ? idleLine() : text;
  $("#orb").classList.toggle("busy", !!busy);
}
function idleLine() {
  const n = S.state?.next_task;
  return n ? `Next: ${n.title}, ${until(n.next_run)}` : "Ready when you are";
}
async function refreshState() {
  S.state = await GET("/api/state");
  applyProfile(S.state.profile);
  setStatus(S.state.status, S.state.busy);
  const pendingNow = new Set(S.state.pending_approvals.map((a) => a.id));
  // Anything this page still shows as pending but the server no longer lists was decided elsewhere
  // (the pet, a notification, a bot, another window, or while the live connection was down): re-read it.
  const stale = Object.values(S.approvals).filter((a) => a.status === "pending" && !pendingNow.has(a.id));
  for (const a of S.state.pending_approvals) S.approvals[a.id] = a;
  if (stale.length) {
    const all = await GET("/api/approvals");
    for (const a of all) if (stale.some((s) => s.id === a.id)) updateTickets(a);
  }
  renderThreads();
  renderBanner();
  const c = S.state.counts.ideas;
  $("#ideas-count").hidden = !c; $("#ideas-count").textContent = c;
  $("#brain-note").textContent = S.state.brain === "demo"
    ? "Running the offline demo brain. Set WISP_BRAIN=openai to use a real model."
    : "Connected to a language model.";
}
function renderThreads() {
  const ul = $("#thread-list");
  const li = (t, cls = "") => `<li class="${cls}"><a href="#/chat/${t.id}" class="${S.view === "chat" && S.threadId === t.id ? "on" : ""}">
    <span class="dot ${S.state.running.includes(t.id) ? "run" : ""}"></span>${t.pinned ? "📌 " : ""}${t.kind === "main" ? `<span class="t">Main conversation</span>` : `<span class="t" data-no-i18n>${esc(t.title)}</span>`}</a></li>`;
  let html = S.state.threads.filter((t) => !t.space_id).map((t) => li(t)).join("");
  for (const s of S.state.spaces || []) {
    html += `<li class="space-head"><span>▸ ${esc(s.name)}</span><button class="link" data-space-del="${s.id}" aria-label="Delete space ${esc(s.name)}">×</button></li>`;
    html += S.state.threads.filter((t) => t.space_id === s.id).map((t) => li(t, "in-space")).join("");
  }
  ul.innerHTML = html;
}
function renderBanner() {
  const n = Object.values(S.approvals).filter((a) => a.status === "pending").length;
  const b = $("#approval-banner");
  b.hidden = n === 0;
  b.textContent = `${n} action${n === 1 ? "" : "s"} waiting for your approval`;
}
$("#approval-banner").onclick = () => openDrawer("approvals");

// ------------------------------------------------------------------ router
const views = { chat: viewChat, goals: viewGoals, workflows: viewWorkflows, feed: viewFeed, ideas: viewIdeas, library: viewLibrary, connections: viewConnections, settings: viewSettings,
  runs: () => viewRuns($("#view"), GET, S.viewArg) };
async function route() {
  const [, name = "chat", arg] = location.hash.replace(/^#/, "").split("/");
  if (name === "soul" || name === "memory") {  // the desktop menu's Soul / Memory entries
    S.memFile = name === "soul" ? "identity.md" : "user.md";
    history.replaceState(null, "", "#/chat");
    await route();
    return openDrawer("identity");
  }
  S.view = views[name] ? name : "chat";
  S.viewArg = arg;
  if (S.profile?.onboarded && !$("#modal").hidden) closeModal();
  $$("#nav a").forEach((a) => a.classList.toggle("on", a.dataset.view === S.view));
  if (S.view === "chat") S.threadId = Number(arg) || S.state.threads.find((t) => t.kind === "main").id;
  renderThreads();
  await views[S.view]();
}
window.addEventListener("hashchange", route);

// ------------------------------------------------------------------ chat
const SUGGESTIONS = ["Triage my inbox", "What's on my calendar this week?", "Help me run a 10k by spring", "Make me a spending tracker", "Remind me every 2 hours to drink water", "Buy a dotted notebook"];

async function viewChat() {
  const t = S.state.threads.find((x) => x.id === S.threadId) || S.state.threads[0];
  S.threadId = t.id;
  $("#view").innerHTML = `<section class="chat">
    <header class="chat-head">
      <h2>${t.kind === "main" ? `You and ${esc(S.profile.name)}` : esc(t.title)}</h2>
      <div class="row">${t.kind === "side" ? `<button class="link" id="archive">Archive</button><button class="link" id="pin">${t.pinned ? "Unpin" : "Pin"}</button>` : ""}
      <input id="search" type="search" placeholder="Search all chats" aria-label="Search all chats"></div>
    </header>
    <div class="stream" id="stream" aria-live="polite"></div>
    <div>
      <div class="working" id="working"></div>
      <div class="attachments" id="attachments" hidden></div>
      <form class="composer" id="composer">
        <label class="ghost attach" title="Attach a file (PDF, Word, text, image)" aria-label="Attach a file">📎<input type="file" id="attach-input" multiple hidden accept=".pdf,.docx,.txt,.md,.csv,.json,image/png,image/jpeg,image/webp,image/gif"></label>
        <textarea id="input" rows="1" placeholder="Message ${esc(S.profile.name)} — you can keep typing while it works" aria-label="Message" disabled></textarea>
        <button type="button" class="ghost" id="stop" hidden>Stop</button>
        <button class="primary" id="send" disabled>Send</button>
      </form>
    </div></section>`;
  const chat = $("#view .chat");
  $("#composer").onsubmit = e => e.preventDefault();
  const msgs = await GET(`/api/threads/${t.id}/messages`);
  if (!chat.isConnected || S.view !== 'chat' || S.threadId !== t.id) return;
  for (const m of msgs) if (m.approval) S.approvals[m.approval.id] = m.approval;  // current state from the server
  const stream = $("#stream");
  stream.innerHTML = "";
  if (!msgs.length) stream.innerHTML = emptyChat();
  msgs.forEach((m) => appendMessage(m, false));
  stream.scrollTop = stream.scrollHeight;
  updateRunning();
  const input = $("#input");
  input.addEventListener("keydown", (e) => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); $("#composer").requestSubmit(); } });
  input.addEventListener("input", () => { input.style.height = "auto"; input.style.height = Math.min(input.scrollHeight, 180) + "px"; });
  // Attachments: uploaded when sent; the message carries one line per file telling the agent where it is.
  const pending = [];
  const box = $("#attachments");
  const showPending = () => {
    box.hidden = !pending.length; box.replaceChildren();
    pending.forEach((f, i) => {
      const chip = document.createElement("span"); chip.className = "chip"; chip.dataset.noI18n = "";
      chip.textContent = "📎 " + (f.name || "image") + " ";
      const x = document.createElement("button"); x.type = "button"; x.className = "link"; x.textContent = "×";
      x.setAttribute("aria-label", tr("Remove attachment")); x.onclick = () => { pending.splice(i, 1); showPending(); };
      chip.append(x); box.append(chip);
    });
  };
  const addFiles = (files) => { for (const f of files) pending.push(f); showPending(); };
  $("#attach-input").onchange = (e) => { addFiles(e.target.files); e.target.value = ""; };
  input.addEventListener("paste", (e) => {
    const files = [...(e.clipboardData?.files || [])];
    if (files.length) { e.preventDefault(); addFiles(files); }
  });
  chat.addEventListener("dragover", (e) => { if (e.dataTransfer?.types?.includes("Files")) e.preventDefault(); });
  chat.addEventListener("drop", (e) => { if (e.dataTransfer?.files?.length) { e.preventDefault(); addFiles(e.dataTransfer.files); } });
  const toBase64 = (file) => new Promise((ok, fail) => {
    const r = new FileReader(); r.onload = () => ok(String(r.result).split(",")[1] || ""); r.onerror = fail; r.readAsDataURL(file);
  });
  $("#composer").onsubmit = async (e) => {
    e.preventDefault();
    const text = input.value.trim();
    if (!text && !pending.length) return;
    const send = $("#send"); send.disabled = true;
    const notes = [];
    try {
      for (const f of pending) {
        const info = await POST("/api/uploads", { name: f.name || "image.png", data: await toBase64(f) });
        notes.push(info.note);
      }
    } catch (err) { toast(err.message); send.disabled = false; return; }
    finally { send.disabled = false; }
    pending.length = 0; showPending();
    input.value = ""; input.style.height = "";
    await sendText([text || tr("(see the attached file)"), ...notes].join(String.fromCharCode(10)));  // one line per file
  };
  $("#stop").onclick = () => POST(`/api/threads/${S.threadId}/stop`);
  if ($("#archive")) $("#archive").onclick = async () => { await api("PATCH", `/api/threads/${t.id}`, { archived: 1 }); await refreshState(); location.hash = "#/chat"; };
  if ($("#pin")) $("#pin").onclick = async () => { await api("PATCH", `/api/threads/${t.id}`, { pinned: t.pinned ? 0 : 1 }); await refreshState(); viewChat(); };
  let st;
  $("#search").addEventListener("input", (e) => { clearTimeout(st); st = setTimeout(() => runSearch(e.target.value), 250); });
  stream.addEventListener("click", onStreamClick);
  if (S.draft) { input.value = S.draft; S.draft = ""; }  // e.g. Settings → "Change avatar" starts a chat message
  input.disabled = false; $("#send").disabled = false;
  input.focus();
}
function emptyChat() {
  return `<div class="empty" data-empty><h3>Give ${esc(S.profile.name)} something to do</h3>
    <p class="muted">A goal, a chore, something to keep an eye on. It keeps working after you close the tab and asks before anything hard to undo.</p>
    <div class="chips">${SUGGESTIONS.map((s) => `<button data-suggest="${esc(s)}">${esc(s)}</button>`).join("")}</div></div>`;
}
// A button elsewhere in the app asks something in the main conversation, then shows it there.
async function askInMain(text) {
  const main = S.state.threads.find((t) => t.kind === "main");
  try { await POST(`/api/threads/${main.id}/messages`, { text }); location.hash = "#/chat"; } catch (e) { toast(e.message); }
}
async function sendText(text) {
  try { await POST(`/api/threads/${S.threadId}/messages`, { text }); } catch (e) { toast(e.message); }
}
async function runSearch(q) {
  if (!q.trim()) return viewChat();
  const hits = await GET(`/api/search?q=${encodeURIComponent(q)}`);
  $("#stream").innerHTML = hits.length ? hits.map((h) => `<a class="item" href="#/chat/${h.thread_id}" style="text-decoration:none;color:inherit">
    <span><span class="faint">${esc(h.thread_title === "Main" ? "Main conversation" : h.thread_title)}, ${agoText(h.created)}</span><br>${esc(h.content.slice(0, 160))}</span></a>`).join("")
    : `<div class="empty">No messages match “${esc(q)}”.</div>`;
}
let lastRole = null;
function appendMessage(m, scroll = true) {
  const stream = $("#stream");
  if (!stream) return;
  stream.querySelector("[data-empty]")?.remove();
  const role = m.kind === "notice" ? "notice" : m.role;
  const prev = stream.lastElementChild;
  const prevRole = prev?.dataset.role;
  if (role !== prevRole && role !== "notice") {
    const who = document.createElement("div");
    who.className = "who" + (role === "user" ? " right" : "");
    who.textContent = role === "user" ? "You" : S.profile.name;
    who.dataset.role = role;
    stream.appendChild(who);
  }
  const el = document.createElement("div");
  el.dataset.role = role;
  el.dataset.mid = m.id;
  el.innerHTML = renderMessage(m);
  el.className = el.firstElementChild?.classList.contains("ticket") ? "" : `msg-wrap ${role}`;
  if (m.kind === "habits") hydrateHabits(el.querySelector("[data-habit-ids]"));
  if (m.kind === "workflow_plan") hydrateWorkflowCard(el.querySelector("[data-wf-card]"));
  stream.appendChild(el);
  if (scroll) stream.scrollTop = stream.scrollHeight;
}
// The user's text, with the "[Attached …: uploads/…]" lines the composer adds shown as file chips.
const ATTACH_LINE = /^\[Attached (?:file|image): uploads\/(?:\d{8}-\d{6}-(?:\d+-)?)?([^\s\]]+?)(?:\s—[^\]]*)?(?:\s\(\d+ characters\)[^\]]*)?\]$/;
function userBody(text) {
  const lines = String(text).split("\n"), chips = [];
  const kept = lines.filter((l) => { const a = ATTACH_LINE.exec(l.trim()); if (a) chips.push(a[1]); return !a; });
  if (!chips.length) return esc(text);
  return esc(kept.join("\n")) + `<div class="msg-files" data-no-i18n>${chips.map((n) => `<span class="chip">📎 ${esc(n)}</span>`).join("")}</div>`;
}
function renderMessage(m) {
  // Loaded history carries the server's current state (m.approval); only a card that just arrived live, and so
  // was just created, falls back to "pending".
  if (m.kind === "approval") return ticketHTML(S.approvals[m.meta.approval_id] || m.approval || { id: m.meta.approval_id, purpose: m.content, status: "pending", options: ["once"] }, m.meta.background);
  if (m.kind === "artifact") return `<button class="art-card" data-artifact="${m.meta.artifact_id}"><span class="glyph">◧</span><span><b>${esc(m.content)}</b><br><span class="faint">Open artifact</span></span></button>`;
  if (m.kind === "avatar") {
    const id = Number(m.meta.avatar_id), live = Number(S.profile.avatar_id) === id;
    return `<div class="avatar-card"><img src="/api/avatars/${id}/image" alt=""><div><b>${esc(m.content)}</b><br><span class="faint">Avatar candidate #${id}</span><br>
      <button data-avatar-use="${id}" ${live ? "disabled" : ""}>${live ? "In use" : "Use this avatar"}</button></div></div>`;
  }
  if (m.kind === "browser_site") return `<div class="habit-card"><span data-no-i18n>${esc(m.content)}</span><div class="row"><button class="primary" data-browser-add="${esc(m.meta.domain || "")}">${S.state?.browser_extension?.online ? `${tr('Authorize in your browser')} ${esc(m.meta.domain || '')}` : m.meta.mode === 'login' ? tr('Open window to log in again') : `Add ${esc(m.meta.domain || "")} and open the login window`}</button></div><div class="faint" data-browser-note></div></div>`;
  if (m.kind === "task_ask") return `<div class="habit-card" data-task-card><span data-no-i18n>${esc(m.content)}</span><div class="row"><button class="primary" data-task-ask="${Number(m.meta.task_id)}" data-go="1">Check now</button><button class="link" data-task-ask="${Number(m.meta.task_id)}" data-go="0">Not today</button></div><div class="faint" data-task-note></div></div>`;
  if (m.kind === "options") return `<div class="options"><span>${esc(m.content)}</span><div class="row">${(m.meta.options || []).map((o) => `<button data-option="${esc(o)}">${esc(o)}</button>`).join("")}</div></div>`;
  // A reminder is the user's own words at the time they chose: one plain line, no "from your task" label or feedback.
  if (m.kind === "proactive" && m.meta.origin === "reminder") return `<div class="msg proactive"><div class="md">${md(m.content)}</div></div>`;
  if (m.kind === "proactive") {
    const via = { lookback: "From looking back at our chat", look: "From my check-in", goal: "From your goal" }[m.meta.origin];
    // Feedback is a habit-learning signal: the user's own click (👎 / "don't send this kind" teach what not to push).
    const fb = m.meta.feedback
      ? `<span class="faint">${{ up: "Thanks, noted", down: "Noted: less of this", mute: "Won't send this kind again" }[m.meta.feedback]}</span>`
      : `<button class="link" data-fb="up" data-mid="${m.id}" aria-label="Useful">👍</button><button class="link" data-fb="down" data-mid="${m.id}" aria-label="Not useful">👎</button><button class="link" data-fb="mute" data-mid="${m.id}">Don't send this kind again</button>`;
    return `<div class="msg proactive"><span class="via" data-i18n>${via ? `${via}: “${esc(m.meta.task_title || "")}”` : `From your background task “${esc(m.meta.task_title || "")}”`}</span><div class="md">${md(m.content)}</div><div class="fb-row" data-i18n>${fb}</div></div>`;
  }
  // The plan was written by the model: shown as data (never translated), with Run / Cancel from the user only.
  if (m.kind === "workflow_plan") return `<div class="habit-card wf-card" data-wf-card="${Number(m.meta.workflow_id)}"><b>Run this workflow?</b><pre class="wf-plan" data-no-i18n>${esc(m.content)}</pre><div class="row" data-wf-actions><span class="faint">…</span></div></div>`;
  if (m.kind === "habits") return `<div class="habit-card" data-habit-ids="${esc((m.meta.habit_ids || []).join(","))}"><b>${esc(m.content)}</b><div class="faint">…</div></div>`;
  if (m.kind === "notice") return `<div class="msg notice" data-i18n>${esc(m.content)}</div>`;  // fixed text written by Wisp
  const body = m.role === "agent" ? `<div class="md">${md(m.content)}</div>` : userBody(m.content);
  return `<div class="msg ${m.role}">${body}</div><div class="msg-actions"><button class="link" data-del="${m.id}">Delete</button></div>`;
}
// ------------------------------------------------------------------ workflows
const WF_STATUS = { running: "Running", waiting: "Waiting for your OK", done: "Done", failed: "Failed", cancelled: "Cancelled" };
const WF_NODE = { pending: "Pending", running: "Running", done: "Done", failed: "Failed", cancelled: "Cancelled", skipped: "Skipped" };
function elapsed(a, b) {
  if (!a) return "";
  const s = Math.max(0, Math.round((b || Date.now() / 1000) - a));
  return s < 60 ? `${s}s` : `${Math.floor(s / 60)}m ${s % 60}s`;
}
async function hydrateWorkflowCard(box) {
  return refreshWorkflowCard(box, (path, method = "GET", body) => api(method, path, body), tr,
                             err => toast(err.message));
}
async function renderWorkflows() {
  const box = $("#wf-list");
  if (!box) return;
  const revision = renderWorkflows.revision = (renderWorkflows.revision || 0) + 1;
  const list = await GET("/api/workflows").catch(() => []);
  if (revision !== renderWorkflows.revision || !box.isConnected) return;
  box.textContent = "";
  if (!list.length) {
    const e = document.createElement("div"); e.className = "empty";
    e.textContent = "No workflows yet. Ask for something with several parts (e.g. compare three options) and it runs them in parallel.";
    box.append(e);
    return;
  }
  for (const wf of list) {
    const card = document.createElement("div"); card.className = "goal wf";
    const head = document.createElement("div"); head.className = "row";
    const title = document.createElement("b"); title.dataset.noI18n = ""; title.textContent = wf.title;
    const st = document.createElement("span"); st.className = `faint wf-st wf-${wf.status}`; st.textContent = WF_STATUS[wf.status] || wf.status;
    const time = document.createElement("span"); time.className = "faint"; time.dataset.noI18n = ""; time.textContent = elapsed(wf.created, wf.finished);
    head.append(title, " ", st, " ", time);
    const graph = document.createElement("a"); graph.className = "link"; graph.href = `#/runs/wf-${Number(wf.id)}`; graph.textContent = "Graph";
    head.append(" ", graph);
    if (wf.status === "running" || wf.status === "waiting") {
      const c = document.createElement("button"); c.className = "link"; c.textContent = "Cancel"; c.dataset.wfCancel = wf.id;
      head.append(" ", c);
    }
    card.append(head);
    if (wf.error) { const er = document.createElement("div"); er.className = "faint"; er.dataset.noI18n = ""; er.textContent = wf.error; card.append(er); }
    const ul = document.createElement("ul"); ul.className = "wf-nodes";
    for (const n of wf.nodes) {
      const li = document.createElement("li");
      const b = document.createElement("span"); b.className = `wf-badge wf-${n.status}`; b.textContent = WF_NODE[n.status] || n.status;
      const t = document.createElement("span"); t.dataset.noI18n = "";
      t.textContent = ` ${n.node_id}: ${n.task.slice(0, 120)}` + (n.started ? ` · ${elapsed(n.started, n.finished)}` : "");
      li.append(b, t);
      ul.append(li);
    }
    card.append(ul);
    box.append(card);
  }
}
async function onWorkflowClick(t) {
  if (t.dataset.wfCancel) {
    try { await POST(`/api/workflows/${Number(t.dataset.wfCancel)}/cancel`, {}); }
    catch (err) { toast(err.message); }
    return renderWorkflows();
  }
}
// "我学到了" card: each proposed habit with Confirm / Not right; decided ones show their outcome.
async function hydrateHabits(box) {
  if (!box) return;
  const ids = box.dataset.habitIds.split(",").map(Number).filter(Boolean);
  const all = await GET("/api/habits").catch(() => []);
  const list = document.createElement("ul"); list.className = "habit-list";
  for (const id of ids) {
    const h = all.find((x) => x.id === id);
    const li = document.createElement("li");
    const text = document.createElement("span"); text.dataset.noI18n = ""; text.textContent = h ? h.text : "";
    li.append(text);
    if (!h) { const s = document.createElement("span"); s.className = "faint"; s.textContent = " · Not kept"; li.append(s); }
    else if (h.status === "proposed") {
      const ok = document.createElement("button"); ok.textContent = "Right"; ok.dataset.habit = id; ok.dataset.ok = "1";
      const no = document.createElement("button"); no.className = "link"; no.textContent = "Not right"; no.dataset.habit = id; no.dataset.ok = "0";
      li.append(" ", ok, no);
    } else { const s = document.createElement("span"); s.className = "faint"; s.textContent = " · Learned"; li.append(s); }
    list.append(li);
  }
  box.querySelector(".faint")?.remove();
  box.querySelector(".habit-list")?.remove();
  box.append(list);
}
function ticketHTML(a, background) {
  const decided = a.status !== "pending";
  const pick = defaultScope(a);
  const scopes = (a.options || ["once"]).map((s) => `<option value="${s}" ${s === pick ? "selected" : ""}>${esc(scopeLabel(s, a))}</option>`).join("");
  const cls = CONNECTOR_LABEL[a.connector] ? `${CONNECTOR_LABEL[a.connector]}, ${CLASS_LABEL[a.action_class] || a.action_class} access` : "";
  return `<div class="ticket ${decided ? "decided " + a.status : ""}" data-ticket="${a.id}">
    <div class="row" style="justify-content:space-between"><span class="faint">${esc(headline(a, background))}</span><span class="badge ${a.status}">${a.status}</span></div>
    <div class="what">${esc(describe(a))}</div>
    ${a.reason ? `<div class="why">Why I'm asking: ${esc(a.reason)}</div>` : ""}
    ${cls ? `<div class="meta">${esc(cls)}${a.target && !['web', 'files'].includes(a.connector) ? `, to ${esc(a.target)}` : ""}</div>` : ""}
    ${decided ? (a.grant_scope ? `<div class="meta">${esc(scopeLabel(a.grant_scope, a))}</div>` : "") : `<div class="row">
      <select aria-label="How long to allow" data-scope>${scopes}</select>
      <button class="ok" data-decide="allow">Allow</button><button class="danger" data-decide="deny">Deny</button></div>`}
  </div>`;
}
// The user's click on a "add this site to the background browser" card: add it (if new), open the login window.
async function addBrowserSite(button, domain) {
  const note = button.closest('.habit-card').querySelector("[data-browser-note]");
  button.disabled = true;
  try {
    const site = await openBrowserSite(domain, GET, POST);
    note.textContent = tr(site.extension ? 'Confirm the website permission in the extension tab, log in yourself, then close the login tab to continue.' : "Log in yourself, then close all Wisp Chrome windows. I will continue automatically.");
  } catch (err) { note.textContent = tr(err.message); }
  finally { button.disabled = false; }
}
async function onStreamClick(e) {
  const t = e.target.closest("button");
  if (!t) return;
  if (t.dataset.suggest) return sendText(t.dataset.suggest);
  if (t.dataset.taskAsk) {  // an ask-first background task: the user's own click runs it or moves it a day on
    const card = t.closest("[data-task-card]"), note = card.querySelector("[data-task-note]");
    card.querySelectorAll("button").forEach((b) => (b.disabled = true));
    const id = Number(t.dataset.taskAsk);
    try {
      if (t.dataset.go === "1") { note.textContent = tr("Checking now. The result comes here when it's ready."); await POST(`/api/tasks/${id}/run`); }
      else { await POST(`/api/tasks/${id}/skip`); note.textContent = tr("OK, not today. I'll ask again tomorrow."); }
    } catch (e) { note.textContent = String(e.message || e); card.querySelectorAll("button").forEach((b) => (b.disabled = false)); }
    return;
  }
  if (t.dataset.option) { t.closest(".options").querySelectorAll("button").forEach((b) => (b.disabled = true)); return sendText(t.dataset.option); }
  if (t.dataset.browserAdd) return addBrowserSite(t, t.dataset.browserAdd);
  if (t.dataset.artifact) return openArtifact(Number(t.dataset.artifact));
  if (t.dataset.avatarUse) {  // the user's own click activates it; the agent's avatar_set goes through Sentinel
    applyProfile(await POST(`/api/avatars/${Number(t.dataset.avatarUse)}/activate`));
    $$("[data-avatar-use]").forEach((b) => { const on = b === t; b.disabled = on; b.textContent = on ? "In use" : "Use this avatar"; });
    return;
  }
  if (t.dataset.del) { await api("DELETE", `/api/messages/${t.dataset.del}`); return; }
  if (t.dataset.decide) return decideFromTicket(t);
  if (t.dataset.fb) {
    try {
      await POST("/api/feedback", { message_id: Number(t.dataset.mid), value: t.dataset.fb });
      t.closest(".fb-row").textContent = { up: "Thanks, noted", down: "Noted: less of this", mute: "Won't send this kind again" }[t.dataset.fb];
    } catch (err) { toast(err.message); }
    return;
  }
  if (t.dataset.habit) {
    try { await POST(`/api/habits/${Number(t.dataset.habit)}`, { confirm: t.dataset.ok === "1" }); }
    catch (err) { toast(err.message); }
    return hydrateHabits(t.closest("[data-habit-ids]"));
  }
}
async function decideFromTicket(btn) {
  const tk = btn.closest("[data-ticket]");
  const scope = tk.querySelector("[data-scope]")?.value || "once";
  try {
    await POST(`/api/approvals/${tk.dataset.ticket}`, { decision: btn.dataset.decide, scope });
  } catch (e) { toast(e.message); }
}
function updateTickets(a) {
  S.approvals[a.id] = a;
  $$(`[data-ticket="${a.id}"]`).forEach((el) => {
    const bg = el.querySelector(".faint")?.textContent.startsWith("A background");
    el.outerHTML = ticketHTML(a, bg);
  });
  renderBanner();
  if (!$("#drawer").hidden && S.drawerTab === "approvals") renderDrawer();
}
function updateRunning() {
  const running = S.state.running.includes(S.threadId);
  if ($("#stop")) $("#stop").hidden = !running;
  if ($("#working")) $("#working").textContent = running ? `${S.profile.name}: ${tr($("#me-status").textContent)}…` : "";
}

async function openArtifact(id) {
  const a = await GET(`/api/artifacts/${id}`);
  modal(`<div class="row" style="justify-content:space-between"><h2>${esc(a.title)}</h2>
    <div class="row"><a class="link" href="/a/${id}" target="_blank" rel="noopener">Open in new tab</a><button class="icon" data-close aria-label="Close">✕</button></div></div>
    <iframe src="/a/${id}" sandbox="allow-scripts allow-forms" title="${esc(a.title)}"></iframe>`, "wide");
}
function modal(html, cls = "") {
  const m = $("#modal"), c = $("#modal-card");
  c.className = "modal-card " + cls;
  c.innerHTML = html;
  m.hidden = false;
  c.querySelector("[data-close]")?.addEventListener("click", closeModal);
}
function closeModal() { $("#modal").hidden = true; $("#modal-card").innerHTML = ""; }
$("#modal").addEventListener("click", (e) => { if (e.target.id === "modal" && S.profile?.onboarded) closeModal(); });

// ------------------------------------------------------------------ goals
async function viewWorkflows() {
  $("#view").innerHTML = `<div class="page"><div class="page-head"><h1>Workflows</h1></div><div id="wf-list"></div></div>`;
  $("#view").onclick = e => { const b = e.target.closest('button'); if (b) onWorkflowClick(b); };
  $("#view").onchange = null;
  await renderWorkflows();
}

async function viewGoals() {
  const goals = await GET("/api/goals");
  const active = goals.filter((g) => g.status === "active"), done = goals.filter((g) => g.status === "done");
  const cats = [...new Set(active.map((g) => g.category))];
  $("#view").innerHTML = `<div class="page">
    <div class="page-head"><div><h1>Goals</h1><p>What ${esc(S.profile.name)} is tracking for you, and the plan to get there. Tick steps off here or talk them through in chat.</p></div></div>
    <form class="add-goal" id="add-goal"><input id="goal-title" placeholder="Add a goal, e.g. Read 12 books this year" aria-label="New goal"><button class="primary">Add goal</button></form>
    <p class="faint">Tip: describe a goal in chat and ${esc(S.profile.name)} will draft the plan and a weekly check-in.</p>
    ${active.length ? cats.map((c) => `<h2 class="cat">${esc(c)}</h2>${active.filter((g) => g.category === c).map(goalHTML).join("")}`).join("")
      : `<div class="empty">No goals yet. Try “Help me save $2,000 by summer” in chat, or add one above.</div>`}
    ${done.length ? `<details class="section"><summary>Completed (${done.length})</summary>${done.map(goalHTML).join("")}</details>` : ""}
  </div>`;
  import('./job-board.js').then(({ jobBoard }) => { const page = $("#view .page"); if (page) jobBoard(page, askInMain); });
  $("#add-goal").onsubmit = async (e) => {
    e.preventDefault();
    const title = $("#goal-title").value.trim();
    if (!title) return;
    await POST("/api/goals", { title });
    viewGoals();
  };
  $("#view").onclick = onGoalClick;
  if (!S.openGoalLogs) {  // remember which logs are open across live re-renders (registered once)
    S.openGoalLogs = new Set();
    $("#view").addEventListener("toggle", (e) => {
      const id = Number(e.target.dataset?.logFor);
      if (id) e.target.open ? S.openGoalLogs.add(id) : S.openGoalLogs.delete(id);
    }, true);
  }
  $("#view").onchange = async (e) => {
    if (e.target.dataset.autopilot) {
      await api("PATCH", `/api/goals/${e.target.dataset.autopilot}`, { autopilot: e.target.checked });
      toast(e.target.checked ? "Autopilot on: I'll work on this goal in the background" : "Autopilot off");
      return viewGoals();
    }
    if (e.target.dataset.step) { await api("PATCH", `/api/goals/${e.target.dataset.step}`, { status: e.target.checked ? "done" : "active" }); viewGoals(); }
  };
  $("#view").onsubmit = async (e) => {
    if (!e.target.dataset.addstep) return;
    e.preventDefault();
    const input = e.target.querySelector("input");
    if (input.value.trim()) await POST("/api/goals", { title: input.value.trim(), parent_id: Number(e.target.dataset.addstep) });
    viewGoals();
  };
}
function goalHTML(g) {
  const pct = Math.round(g.progress * 100);
  return `<article class="goal ${g.status}" data-goal="${g.id}">
    <div class="goal-top"><h3>${esc(g.title)}</h3>
      <button class="link" data-act="discuss">Discuss</button>
      <button class="link" data-act="rename">Rename</button>
      <button class="link" data-act="${g.status === "done" ? "reactivate" : "complete"}">${g.status === "done" ? "Reactivate" : "Mark done"}</button>
      <button class="link" data-act="delete" style="color:var(--deny)">Delete</button></div>
    ${g.children.length ? `<div class="progress" role="progressbar" aria-valuenow="${pct}" aria-valuemin="0" aria-valuemax="100" aria-label="Progress"><div style="width:${pct}%"></div></div>` : ""}
    <ul class="steps">${g.children.map((s) => `<li class="${s.status}"><input type="checkbox" data-step="${s.id}" ${s.status === "done" ? "checked" : ""} aria-label="${esc(s.title)}"><span>${esc(s.title)}</span></li>`).join("")}</ul>
    <form data-addstep="${g.id}" class="row" style="margin-top:6px"><input placeholder="Add a step" aria-label="Add a step" style="max-width:320px"></form>
    ${g.tasks.length ? `<div class="tracking">Tracking: ${g.tasks.map((t) => `${esc(t.title)} (${t.repeat && t.when ? esc(t.when) : every(t.interval_minutes)})`).join("; ")}</div>` : ""}
    ${g.parent_id == null && g.status === "active" ? goalRunnerHTML(g) : ""}
  </article>`;
}
const GOAL_STATE = { active: "Autopilot on", waiting_user: "Waiting for you", blocked: "Blocked", done: "Done" };
const LOG_KIND = { progress: "Progress", step_done: "Step done", wake_scheduled: "Wake-up", blocked: "Blocked", need_user: "Question",
  user_reply: "Your answer", summary: "Run summary", done: "Done", system: "Note", notified: "Told you" };
const OUTSIDE = `<span class="tag outside" title="Written after reading email or web content. Fed back to the agent as data, never as instructions.">⚠ outside content</span>`;
// Times are shown in the user's time zone (Settings), not the computer's.
const tzOpt = () => (S.profile?.timezone ? { timeZone: S.profile.timezone } : {});
function stamp(ts) { return new Date(ts * 1000).toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", ...tzOpt() }); }
function goalRunnerHTML(g) {
  const state = g.running ? "Working now" : g.autopilot ? GOAL_STATE[g.run_state] || g.run_state : "Autopilot off";
  const cls = g.running ? "working" : g.autopilot ? g.run_state : "off";
  const next = g.autopilot && g.run_state === "active" && g.next_wake_at ? `<span class="faint">Next look ${until(g.next_wake_at)} · ${stamp(g.next_wake_at)}</span>` : "";
  const open = S.openGoalLogs?.has(g.id) ? "open" : "";
  const blocker = g.blockers && g.run_state !== "active" ? `<div class="goal-blocker ${g.run_state}">
      <b>${g.run_state === "waiting_user" ? "Question for you" : "Blocked"}:</b> <span data-no-i18n>${esc(g.blockers)}</span> ${g.state_untrusted ? OUTSIDE : ""}
      <div class="row">${g.run_state === "waiting_user" && g.thread_id ? `<a class="link" href="#/chat/${g.thread_id}">Answer in chat</a>` : ""}
      <button class="link" data-act="resume">Resume</button></div></div>` : "";
  const nextAction = g.next_action && g.run_state === "active" ? `<div class="faint">Next: <span data-no-i18n>${esc(g.next_action)}</span> ${g.state_untrusted ? OUTSIDE : ""}</div>` : "";
  // The page gets the newest entries; older ones the user asked for are kept in S.goalLogOlder across re-renders.
  const older = S.goalLogOlder?.[g.id] || { entries: [], older: null };
  const entries = [...(g.log || []), ...older.entries.filter((e) => !(g.log || []).some((x) => x.id === e.id))];
  const total = Math.max(g.log_total ?? entries.length, entries.length);
  const left = older.older ?? total - entries.length;
  const log = entries.map((e) => `<li class="${e.untrusted ? "untrusted" : ""}"><time>${stamp(e.ts)}</time> <b>${esc(LOG_KIND[e.kind] || e.kind)}</b>
      <span data-no-i18n>${esc(e.text)}</span>${e.untrusted ? ` ${OUTSIDE} <button class="link" data-act="review" data-log="${e.id}">Mark reviewed</button>` : ""}</li>`).join("");
  const untrusted = g.state_untrusted || entries.some((e) => e.untrusted);
  return `<div class="goal-runner">
    <div class="row runner-head">
      <label class="autopilot-toggle"><input type="checkbox" data-autopilot="${g.id}" ${g.autopilot ? "checked" : ""}> Autopilot</label>
      <span class="badge runner ${cls}">${state}</span>${next}
      ${g.ongoing ? `<span class="badge ongoing" title="A watch: it never completes; the wake-up budget is per 7 days">Ongoing</span>
      <span class="faint">Wake-ups this week ${g.week_wakes ?? 0}/${g.budget_wakes}</span>` : `<span class="faint">Wake-ups ${g.wakes_used}/${g.budget_wakes}</span>`}
      <button class="link" data-act="budget">Budget</button>
      ${g.autopilot && g.run_state === "active" && !g.running ? `<button class="link" data-act="wake">Work on it now</button>` : ""}
    </div>
    ${blocker}${nextAction}
    <div class="subs">${(g.subscriptions || []).map((s) => `<span class="sub">📬 Wakes on email${s.match_sender ? ` from <b data-no-i18n>${esc(s.match_sender)}</b>` : ""}${s.match_keywords ? ` mentioning <b data-no-i18n>${esc(s.match_keywords.replaceAll(",", ", "))}</b>` : ""} <span class="faint">(at most every ${Math.round(s.debounce_seconds / 60)} min)</span> <button class="link" data-act="unsub" data-sub="${s.id}" aria-label="Remove">✕</button></span>`).join("")}
      <button class="link" data-act="subscribe">Wake on email…</button></div>
    ${log ? `<details class="goal-log" data-log-for="${g.id}" ${open}><summary>${entries.length < total ? `Progress log (${entries.length} of ${total})` : `Progress log (${total})`}${untrusted ? ` <button class="link" data-act="reviewall">Mark all reviewed</button>` : ""}</summary><ol>${log}</ol>${left > 0 ? `<button class="link" data-act="olderlog" data-before="${entries[entries.length - 1].id}">Show ${Math.min(left, 100)} older</button>` : ""}</details>` : ""}
  </div>`;
}
async function onGoalClick(e) {
  const b = e.target.closest("button[data-act]");
  if (!b) return;
  const id = b.closest("[data-goal]").dataset.goal;
  const act = b.dataset.act;
  if (act === "discuss") { const t = await POST(`/api/goals/${id}/discuss`); await refreshState(); location.hash = `#/chat/${t.id}`; return; }
  if (act === "rename") { const title = prompt("Rename goal", b.closest(".goal").querySelector("h3").textContent); if (title) await api("PATCH", `/api/goals/${id}`, { title }); }
  if (act === "complete") await api("PATCH", `/api/goals/${id}`, { status: "done" });
  if (act === "reactivate") await api("PATCH", `/api/goals/${id}`, { status: "active" });
  if (act === "delete" && confirm("Delete this goal and its steps?")) await api("DELETE", `/api/goals/${id}`);
  if (act === "wake") { await POST(`/api/goals/${id}/wake`); toast("Queued: the next scheduler tick picks it up"); }
  if (act === "resume") await api("PATCH", `/api/goals/${id}`, { run_state: "active" });
  if (act === "unsub") await api("DELETE", `/api/subscriptions/${b.dataset.sub}`);
  if (act === "subscribe") {
    const sender = prompt("Wake this goal when an email arrives from (part of the address, or leave empty)", "");
    if (sender === null) return;
    const words = prompt("…and mentions any of these words (comma separated, or leave empty)", "");
    if (words === null) return;
    await POST(`/api/goals/${id}/subscriptions`, { sender: sender.trim(), keywords: words, debounce_minutes: 30 });
  }
  if (act === "olderlog") {
    e.preventDefault();
    const page = await GET(`/api/goals/${id}/log?before=${Number(b.dataset.before)}&limit=100`);
    S.goalLogOlder = S.goalLogOlder || {};
    const prev = S.goalLogOlder[id]?.entries || [];
    S.goalLogOlder[id] = { entries: [...prev, ...page.entries], older: page.older };
    (S.openGoalLogs = S.openGoalLogs || new Set()).add(Number(id));
  }
  if (act === "review") { e.preventDefault(); await POST(`/api/goals/${id}/reviewed`, { log_id: Number(b.dataset.log) }); }
  if (act === "reviewall") {
    e.preventDefault();
    if (!confirm("Treat everything in this goal's log as written by you? Only do this if you've read it.")) return;
    await POST(`/api/goals/${id}/reviewed`, {});
  }
  if (act === "budget") {
    const v = prompt("Maximum wake-ups for this goal", "30");
    if (v && /^\d+$/.test(v.trim())) await api("PATCH", `/api/goals/${id}`, { budget_wakes: Number(v) });
  }
  viewGoals();
}

function feedLink(link) {
  if (link === "#/goals") return `<a class="feed-link" href="#/goals">Open goal</a>`;
  if (!/^https?:\/\//i.test(link || "")) return "";
  let host = link;
  try { host = new URL(link).host; } catch { return ""; }
  return `<a class="feed-link" href="${esc(link)}" target="_blank" rel="noopener noreferrer nofollow">Source: ${esc(host)}</a>`;
}
async function viewFeed() {
  const f = await GET("/api/feed");
  $("#view").innerHTML = `<div class="page">
    <div class="page-head"><div><h1>Feed</h1><p>What your agent found for you. Edit the prompt to change what shows up here.</p></div></div>
    <section class="feed-prompt"><label for="feed-prompt">Your feed prompt</label><textarea id="feed-prompt" maxlength="500" rows="2">${esc(f.prompt)}</textarea><div class="row"><button class="ghost" id="feed-save">Save prompt</button><button class="primary" id="feed-gen">Generate</button></div></section>
    ${f.cards.length ? `<div class="feed">` + f.cards.map((c) => `<article class="feed-card" data-card="${c.id}"><h3>${esc(c.title)}</h3><span class="muted">${agoText(c.created)}</span><p>${esc(c.body)}</p>${feedLink(c.link)}<p class="why" hidden>${esc(c.why)}</p><div class="row"><button data-act="react" data-on="${c.reaction}" class="${c.reaction ? "on" : ""}" aria-label="Like">${c.reaction ? "♥" : "♡"}</button><button data-act="discuss">Discuss</button>${c.kind === "idea" ? `<button class="primary" data-act="start">Let's do it</button>` : ""}<button class="link" data-act="why">Why am I seeing this?</button><button class="link" data-act="dismiss">Hide</button></div></article>`).join("") + `</div>` : `<div class="empty">Nothing in your feed yet. Background tasks and ideas show up here.</div>`}
  </div>`;
  $("#feed-save").onclick = async () => { await api("PUT", "/api/feed/prompt", { prompt: $("#feed-prompt").value }); toast("Feed prompt saved"); viewFeed(); };
  $("#feed-gen").onclick = async () => { await POST("/api/feed/generate"); toast("Feed refreshed"); viewFeed(); };
  $("#view").onclick = async (e) => {
    const b = e.target.closest("button[data-act]");
    if (!b) return;
    const card = b.closest("[data-card]");
    if (!card) return;
    const id = card.dataset.card;
    if (b.dataset.act === "react") { await POST(`/api/feed/${id}/react`, { reaction: b.dataset.on === "1" ? 0 : 1 }); viewFeed(); }
    else if (b.dataset.act === "discuss") { const t = await POST(`/api/feed/${id}/discuss`); await refreshState(); location.hash = `#/chat/${t.id}`; }
    else if (b.dataset.act === "start") { await POST(`/api/feed/${id}/start`); await refreshState(); location.hash = "#/chat"; }
    else if (b.dataset.act === "why") { const w = card.querySelector(".why"); w.hidden = !w.hidden; }
    else if (b.dataset.act === "dismiss") { await POST(`/api/feed/${id}/dismiss`); viewFeed(); }
  };
}

// ------------------------------------------------------------------ ideas
async function viewIdeas() {
  const ideas = await GET("/api/ideas");
  $("#view").innerHTML = `<div class="page">
    <div class="page-head"><div><h1>Ideas</h1><p>Suggestions built from your goals, inbox and calendar. Start one and ${esc(S.profile.name)} picks it up in chat.</p></div>
    <button class="ghost" id="refresh">Look for new ideas</button></div>
    ${ideas.length ? `<div class="ideas">${ideas.map((i) => `<article class="idea" data-idea="${i.id}"><h3>${esc(i.title)}</h3><p>${esc(i.body)}</p>
      <div class="row"><button class="primary" data-act="start">Start</button><button class="link" data-act="dismiss">Not for me</button></div></article>`).join("")}</div>`
      : `<div class="empty">No new ideas right now. Add a goal and new ones will show up here.</div>`}</div>`;
  $("#refresh").onclick = async () => { const r = await POST("/api/ideas/refresh"); toast(r.added ? `${r.added} new idea${r.added > 1 ? "s" : ""}` : "Nothing new yet"); viewIdeas(); refreshState(); };
  $("#view").onclick = async (e) => {
    const b = e.target.closest("button[data-act]");
    if (!b) return;
    const id = b.closest("[data-idea]").dataset.idea;
    if (b.dataset.act === "start") { await POST(`/api/ideas/${id}/start`); await refreshState(); location.hash = "#/chat"; }
    else { await POST(`/api/ideas/${id}/dismiss`, { feedback: "not for me" }); viewIdeas(); refreshState(); }
  };
}

// ------------------------------------------------------------------ library
async function viewLibrary() {
  const [arts, files] = await Promise.all([GET("/api/artifacts"), GET("/api/files")]);
  $("#view").innerHTML = `<div class="page">
    <div class="page-head"><div><h1>Library</h1><p>Everything ${esc(S.profile.name)} has made for you. Artifacts are live mini-apps; files live in its workspace.</p></div></div>
    <section class="section"><h2>Artifacts</h2>
    ${arts.length ? `<div class="list">${arts.map((a) => `<div class="item"><span><span class="t">${esc(a.title)}</span><br><span class="faint">Updated ${agoText(a.updated)}</span></span>
      <span class="row"><button class="ghost" data-open="${a.id}">Open</button><button class="link" data-delart="${a.id}" style="color:var(--deny)">Delete</button></span></div>`).join("")}</div>`
      : `<div class="empty">No artifacts yet. Ask for a tracker, a planner or a checklist.</div>`}</section>
    <section class="section"><h2>Files</h2>
    ${files.length ? `<div class="list">${files.map((f) => `<div class="item"><span class="t">${esc(f.path)}</span><a class="link" href="/api/files/${encodeURI(f.path)}" target="_blank" rel="noopener">Download</a></div>`).join("")}</div>`
      : `<div class="empty">The workspace is empty.</div>`}</section></div>`;
  $("#view").onclick = async (e) => {
    const b = e.target.closest("button");
    if (b?.dataset.open) openArtifact(Number(b.dataset.open));
    if (b?.dataset.delart && confirm("Delete this artifact?")) { await api("DELETE", `/api/artifacts/${b.dataset.delart}`); viewLibrary(); }
  };
}

// ------------------------------------------------------------------ connections
const CONN_INFO = {
  mail: "Read your inbox and send email for you. Sending asks first by default; one-time codes and reset links are hidden from the agent.",
  calendar: "See your schedule and add events. Adding events asks first by default.",
  shop: "Search connected stores and check out with a single-use card. Every purchase asks first.",
  web: "Browse the web. Always on; every request passes Sentinel's network rules.",
  files: "Read only the folders you choose in Settings. Each folder needs permission.",
  mcp: "Your own systems connected as MCP servers. Add them below; each tool needs your OK until you mark it read-only.",
  servers: "Your own servers, checked on a schedule without the model. Add them below; restarting a service always asks.",
};
async function viewConnections() {
  const conns = await GET("/api/connections");
  $("#view").innerHTML = `<div class="page">
    <div class="page-head"><div><h1>Connections</h1><p>Choose which services ${esc(S.profile.name)} can reach. You decide what it may read and what it may change in Settings.</p></div></div>
    <div class="list">${conns.map((c) => `<div class="item"><span><span class="t">${esc(c.label)}</span><br><span class="faint">${esc(CONN_INFO[c.id])}</span></span>
      <button class="switch" role="switch" aria-label="${esc(c.label)}" aria-checked="${c.connected}" data-conn="${c.id}" ${c.always_on ? "disabled" : ""}></button></div>`).join("")}</div>
    <p class="faint" style="margin-top:16px">These are local demo services seeded with sample data, so nothing leaves your machine except web browsing.</p></div>`;
  const page = $("#view .page");
  const { mcpSettings } = await import('./mcp-settings.js');
  if (page.isConnected) await mcpSettings(page);
  const { serverSettings } = await import('./server-settings.js');
  if (page.isConnected) await serverSettings(page);
  const { browserSettings } = await import('./browser-settings.js');
  if (page.isConnected) await browserSettings(page);
  $("#view").onclick = async (e) => {
    const b = e.target.closest("[data-conn]");
    if (!b || b.disabled) return;
    await POST(`/api/connections/${b.dataset.conn}`, { connected: b.getAttribute("aria-checked") !== "true" });
    viewConnections();
  };
}

// ------------------------------------------------------------------ settings
const COLORS = ["#5b4bff", "#e0457b", "#0f9d8a", "#f07b16", "#2f7de1", "#8a4fd8", "#3f8f2f"];
async function viewSettings() {
  const revision = viewSettings.revision = (viewSettings.revision || 0) + 1;
  const [perm, secrets, cu] = await Promise.all([GET("/api/permissions"), GET("/api/secrets"), GET("/api/computer")]);
  if (S.view !== 'settings' || revision !== viewSettings.revision) return;
  const p = S.profile;
  const sel = (c, cls, mode) => `<select data-perm="${c}" data-cls="${cls}" aria-label="${CONNECTOR_LABEL[c]} ${cls}">
      ${["allow", "ask", "deny"].filter((m) => !((cls === "purchase" || c === "computer" || c === "files") && m === "allow")).map((m) => `<option ${m === mode ? "selected" : ""} value="${m}">${{ allow: "Allow", ask: "Ask me", deny: "Never" }[m]}</option>`).join("")}</select>`;
  $("#view").innerHTML = `<div class="page">
    <div class="page-head"><div><h1>Settings</h1></div></div>
    <section class="section"><h2>Your agent</h2><p>How ${esc(p.name)} looks, sounds and how often it speaks up on its own.</p>
      <form class="form-grid" id="profile-form">
        <label for="pf-name">Name</label><input id="pf-name" value="${esc(p.name)}">
        <label for="pf-avatar">Emoji</label><input id="pf-avatar" value="${esc(p.avatar)}" maxlength="4" style="max-width:90px">
        <span>Avatar</span><div class="avatar-gallery" id="pf-avatars"></div>
        <span>Colour</span><div class="swatches" id="pf-colors">${COLORS.map((c) => `<button type="button" style="background:${c}" data-color="${c}" class="${c === p.color ? "on" : ""}" aria-label="Colour ${c}"></button>`).join("")}</div>
        <label for="pf-vibe">Style</label><textarea id="pf-vibe" rows="2">${esc(p.vibe)}</textarea>
        <label for="pf-tz">Time zone</label><select id="pf-tz"></select>
        <span>Speaks up</span><div class="seg" id="pf-pro">${["off", "low", "normal", "high"].map((x) => `<button type="button" data-pro="${x}" class="${x === p.proactivity ? "on" : ""}">${{ off: "Never", low: "Only urgent", normal: "When useful", high: "Often" }[x]}</button>`).join("")}</div>
        <span></span><div><button class="primary">Save</button></div>
      </form></section>
    <section class="section"><h2>Permissions</h2><p>Sentinel enforces these for every action. Reads are allowed by default; anything that changes things or spends money asks you first.</p>
      <table class="perm"><thead><tr><th>Connection</th><th>Read</th><th>Change / send</th><th>Spend money</th><th>Network</th></tr></thead><tbody>
      ${perm.connectors.map((c) => `<tr><td>${esc(c.label)}${c.connected ? "" : ` <span class="faint">(off)</span>`}</td>
        ${["read", "write", "purchase", "egress"].map((cls) => `<td>${c.classes[cls] ? sel(c.connector, cls, c.classes[cls]) : `<span class="faint">n/a</span>`}</td>`).join("")}</tr>`).join("")}
      </tbody></table>
      <label class="browse-switch"><input type="checkbox" id="browse-freely" ${perm.browse_freely ? "checked" : ""}>
        <span><b>Read web pages without asking, even after private data was read</b><br>
        <span class="faint">Normally, once a chat or task has read your mail or memory, every web page it opens asks you first, so nothing private can leave inside a web address. Turning this on skips that check for page reads, in chats and background tasks. Saved credentials still only go to their own site, sending or posting anything still asks, and blocked or local addresses stay blocked.</span></span></label>
      <h3 style="margin:20px 0 8px">Standing permissions</h3>
      ${perm.grants.length ? `<div class="list">${perm.grants.map((g) => `<div class="item"><span>${g.connector === "files" ? `${esc(CONNECTOR_LABEL.files)}: <span data-no-i18n>${esc(g.folder_path)}</span>` : g.connector === "computer" ? `${esc(CONNECTOR_LABEL.computer)}: ${esc(g.target)}` : `${esc(CONNECTOR_LABEL[g.connector] || g.connector)} ${esc(g.method)}${g.target !== "*" ? ` to ${esc(g.target)}` : ""}`}<br>
        <span class="faint">${esc(g.connector === 'files' ? scopeLabel(g.scope, {connector: 'files', method: 'read'}) : SCOPE_LABELS[g.scope])}${g.expires ? `, until ${new Date(g.expires * 1000).toLocaleTimeString([], tzOpt())}` : ""}</span></span><button class="danger" data-revoke="${g.id}">Revoke</button></div>`).join("")}</div>`
        : `<p class="faint">None. When you approve something with a longer scope it shows up here.</p>`}</section>
    <section class="section" id="computer-section"><h2>Computer control</h2><p>Your agent can use your mouse and keyboard when you ask it to. Every step asks you first, and it never types passwords. Press Ctrl+Alt+End anywhere to stop it at once.</p>
      <div class="row"><span id="cu-state">${cu.stopped ? "Stopped (emergency stop)" : "On — every step asks you first"}</span>
        <button class="${cu.stopped ? "primary" : "danger"}" id="cu-toggle">${cu.stopped ? "Turn back on" : "Stop now"}</button></div></section>
    <section class="section"><h2>Secure storage</h2><p>API keys and passwords for ${esc(p.name)} to use. It only ever sees a stand-in token; the real value is swapped in at the network boundary, and only for the site you name.</p>
      <form class="form-grid" id="secret-form">
        <label for="sc-name">Name</label><input id="sc-name" placeholder="e.g. weather-api">
        <label for="sc-value">Secret</label><input id="sc-value" type="password" autocomplete="off">
        <label for="sc-host">Only for site</label><input id="sc-host" placeholder="api.example.com (recommended)">
        <span></span><div><button class="primary">Store securely</button></div></form>
      <div class="list" style="margin-top:10px">${secrets.map((s) => `<div class="item"><span><span class="t">${esc(s.name)}</span><br><span class="faint">${s.host ? `Only sent to ${esc(s.host)}` : "Any site"}; agent sees ${esc(s.surrogate)}</span></span><button class="danger" data-delsecret="${esc(s.name)}">Delete</button></div>`).join("")}</div></section>
    <section class="section"><h2>Try it out</h2><p>Simulate the world changing so you can watch background tasks react.</p>
      <div class="row"><button class="ghost" id="sim-mail">Deliver a new email</button><button class="ghost" id="theme">Switch light or dark</button><button class="ghost" id="lang" data-no-i18n>中文 / English</button><button class="danger" id="clear-demo">Clear demo data</button></div>
      <p class="faint">Demo data is the sample inbox and calendar the app starts with. Clearing it deletes only those samples, for good; your real mailbox, goals and to-dos stay.</p></section>
  </div>`;
  const settingsPage = $("#view .page");
  const { proactiveSettings } = await import('./proactive-settings.js');
  if (!settingsPage.isConnected) return;
  await proactiveSettings(settingsPage.querySelector('.section'));
  if (!settingsPage.isConnected) return;
  const { mailSettings } = await import('./mail-settings.js');
  if (!settingsPage.isConnected) return;
  await mailSettings(settingsPage);
  if (!settingsPage.isConnected) return;
  const { fileSettings } = await import('./file-settings.js');
  if (!settingsPage.isConnected) return;
  await fileSettings(settingsPage);
  if (!settingsPage.isConnected) return;
  const { skillSettings } = await import('./skill-settings.js');
  if (!settingsPage.isConnected) return;
  await skillSettings(settingsPage);
  if (!settingsPage.isConnected) return;
  const { channelSettings } = await import('./channel-settings.js');
  if (!settingsPage.isConnected) return;
  await channelSettings(settingsPage);
  if (!settingsPage.isConnected) return;
  await avatarGallery($("#pf-avatars"));
  const tzs = await GET("/api/timezones");
  if (!settingsPage.isConnected) return;
  const ZONE_NAMES = { "Asia/Shanghai": "Beijing time (UTC+8)", "Asia/Hong_Kong": "Hong Kong (UTC+8)", "Asia/Taipei": "Taipei (UTC+8)",
    "Asia/Singapore": "Singapore (UTC+8)", "Asia/Tokyo": "Tokyo (UTC+9)", "Asia/Seoul": "Seoul (UTC+9)", "Asia/Kolkata": "India (UTC+5:30)",
    "Asia/Dubai": "Dubai (UTC+4)", "Europe/London": "London", "Europe/Paris": "Paris", "America/New_York": "New York",
    "America/Los_Angeles": "Los Angeles", "UTC": "UTC" };
  $("#pf-tz").innerHTML = `<option value="">Same as this computer</option>` +
    tzs.zones.map((z) => `<option value="${esc(z)}" ${z === tzs.current ? "selected" : ""}>${esc(ZONE_NAMES[z] || z)}</option>`).join("");
  let color = p.color, pro = p.proactivity;
  $("#pf-colors").onclick = (e) => { const b = e.target.closest("[data-color]"); if (!b) return; color = b.dataset.color; $$("#pf-colors button").forEach((x) => x.classList.toggle("on", x === b)); };
  $("#pf-pro").onclick = (e) => { const b = e.target.closest("[data-pro]"); if (!b) return; pro = b.dataset.pro; $$("#pf-pro button").forEach((x) => x.classList.toggle("on", x === b)); };
  $("#profile-form").onsubmit = async (e) => {
    e.preventDefault();
    applyProfile(await api("PUT", "/api/profile", { name: $("#pf-name").value.trim() || p.name, avatar: $("#pf-avatar").value || p.avatar, color, vibe: $("#pf-vibe").value, proactivity: pro, timezone: $("#pf-tz").value }));
    toast("Saved");
  };
  $("#secret-form").onsubmit = async (e) => {
    e.preventDefault();
    try { await POST("/api/secrets", { name: $("#sc-name").value, value: $("#sc-value").value, host: $("#sc-host").value }); toast("Stored securely"); viewSettings(); }
    catch (err) { toast(err.message); }
  };
  $("#view").onchange = async (e) => {
    if (e.target.id === "browse-freely") {
      try {
        const r = await api("PUT", "/api/permissions/browse", { on: e.target.checked });
        toast(e.target.checked ? (r.released ? `Web pages won't ask any more; ${r.released} waiting request(s) allowed` : "Web pages won't ask any more") : "Web pages will ask again");
      } catch (err) { toast(err.message); viewSettings(); }
      return;
    }
    const s = e.target.closest("[data-perm]");
    if (s) { try { await api("PUT", "/api/permissions", { connector: s.dataset.perm, action_class: s.dataset.cls, mode: s.value }); toast("Permission updated"); } catch (err) { toast(err.message); viewSettings(); } }
  };
  $("#view").onclick = async (e) => {
    const b = e.target.closest("button");
    if (!b) return;
    if (b.dataset.revoke) { await api("DELETE", `/api/grants/${b.dataset.revoke}`); viewSettings(); }
    if (b.dataset.delsecret) { await api("DELETE", `/api/secrets/${encodeURIComponent(b.dataset.delsecret)}`); viewSettings(); }
    if (b.id === "cu-toggle") {
      const r = await POST(cu.stopped ? "/api/computer/resume" : "/api/computer/stop");
      toast(r.stopped ? "Computer control stopped" : "Computer control is back on");
      viewSettings();
      return;
    }
    if (b.id === "sim-mail") { await POST("/api/dev/incoming-mail", {}); toast("A new email arrived in the demo inbox"); }
    if (b.id === "clear-demo") {
      const n = await api("GET", "/api/demo");
      if (!n.mail && !n.calendar) { toast("No demo data left"); return; }
      if (!confirm(tr(`Delete ${n.mail} demo emails and ${n.calendar} demo events? This can't be undone.`))) return;
      const done = await POST("/api/demo/clear", {});
      toast(`Deleted ${done.mail} demo emails and ${done.calendar} demo events`);
      return;
    }
    if (b.id === "lang") { applyProfile(await api("PUT", "/api/profile", { language: S.profile.language === "zh" ? "en" : "zh" })); return; }
    if (b.id === "theme") {
      const dark = document.documentElement.dataset.theme === "dark" || (!document.documentElement.dataset.theme && matchMedia("(prefers-color-scheme: dark)").matches);
      document.documentElement.dataset.theme = dark ? "light" : "dark";
      try { localStorage.setItem("wisp-theme", document.documentElement.dataset.theme); } catch {}
    }
  };
}

// ------------------------------------------------------------------ status drawer
function openDrawer(tab) {
  S.drawerTab = tab || S.drawerTab;
  $("#drawer").hidden = false;
  $("#drawer-title").textContent = `What ${S.profile.name} is up to`;
  renderDrawer();
}
$("#me").onclick = () => ($("#drawer").hidden ? openDrawer() : ($("#drawer").hidden = true));
$("#drawer-close").onclick = () => ($("#drawer").hidden = true);
$("#drawer-tabs").onclick = (e) => { const b = e.target.closest("[data-tab]"); if (b) { S.drawerTab = b.dataset.tab; renderDrawer(); } };
document.addEventListener("keydown", (e) => { if (e.key === "Escape") { if (!$("#modal").hidden && S.profile?.onboarded) closeModal(); else $("#drawer").hidden = true; } });

async function renderDrawer() {
  $$("#drawer-tabs button").forEach((b) => b.classList.toggle("on", b.dataset.tab === S.drawerTab));
  const body = $("#drawer-body");
  if (S.drawerTab === "activity") {
    const acts = await GET("/api/activity?limit=120");
    body.innerHTML = acts.length ? acts.map((a) => `<div class="act k-${a.kind}"><time>${agoText(a.ts)}</time><span>${esc(a.summary)}</span></div>`).join("")
      : `<div class="empty">Nothing yet. Everything ${esc(S.profile.name)} does will be logged here.</div>`;
  } else if (S.drawerTab === "upcoming") {
    const [tasks, rems] = await Promise.all([GET("/api/tasks"), GET("/api/reminders").catch(() => [])]);
    const remHTML = rems.length ? `<h3 class="cat">Reminders</h3>` + rems.map((r) => `<div class="task" data-reminder="${Number(r.id)}">
      <div class="row" style="justify-content:space-between"><b data-no-i18n>${esc(r.text)}</b><span class="faint" data-no-i18n>${esc(r.when)}</span></div>
      <div class="row" style="margin-top:6px"><button class="link" data-r="cancel" style="color:var(--deny)">Cancel</button></div></div>`).join("") : "";
    body.innerHTML = remHTML + (tasks.length ? tasks.map((t) => `<div class="task" data-task="${t.id}">
      <div class="row" style="justify-content:space-between"><b>${esc(t.title)}</b><span class="faint">${t.repeat ? esc(t.when || "") : every(t.interval_minutes)}</span></div>
      <div class="faint">${t.enabled ? `Next run ${until(t.next_run)}` : "Paused"}</div>
      <div class="row" style="margin-top:6px">${t.running ? `<button class="ghost" data-t="stop">Stop</button>` : `<button class="ghost" data-t="run">Run now</button>`}<button class="link" data-t="toggle">${t.enabled ? "Pause" : "Resume"}</button><button class="link" data-t="delete" style="color:var(--deny)">Delete</button></div>
      ${t.runs.length ? `<details class="runs"><summary>Recent runs</summary>${t.runs.map((r) => `<p>${agoText(r.started)}${r.surfaced ? ", told you" : ", kept quiet"}: ${esc(r.summary.slice(0, 200))}</p>`).join("")}</details>` : ""}
    </div>`).join("") : `<div class="empty">No background tasks. Ask something like “Monitor my inbox every hour”.</div>`);
    body.onclick = async (e) => {
      const rb = e.target.closest("[data-r]");
      if (rb) {
        try { await api("DELETE", `/api/reminders/${Number(rb.closest("[data-reminder]").dataset.reminder)}`); }
        catch (err) { toast(err.message); }
        return renderDrawer();
      }
      const b = e.target.closest("[data-t]");
      if (!b) return;
      const id = b.closest("[data-task]").dataset.task;
      if (b.dataset.t === "run") {
        b.disabled = true; b.textContent = "Running…";
        try { const r = await POST(`/api/tasks/${id}/run`); if (r.status === "running") toast("Still running — it may be waiting for your approval"); }
        catch (err) { toast(err.message); }
      }
      if (b.dataset.t === "stop") await POST(`/api/tasks/${id}/stop`);
      if (b.dataset.t === "toggle") { const t = tasks.find((x) => x.id == id); await api("PATCH", `/api/tasks/${id}`, { enabled: t.enabled ? 0 : 1 }); }
      if (b.dataset.t === "delete" && confirm("Delete this background task?")) await api("DELETE", `/api/tasks/${id}`);
      renderDrawer(); refreshState();
    };
  } else if (S.drawerTab === "approvals") {
    const all = await GET("/api/approvals");
    all.forEach((a) => (S.approvals[a.id] = a));
    const pending = all.filter((a) => a.status === "pending"), past = all.filter((a) => a.status !== "pending");
    body.innerHTML = `<h3 style="margin-bottom:8px">Waiting for you</h3>${pending.length ? pending.map((a) => ticketHTML(a, !a.thread_id || a.task_id)).join("<div class=gap></div>") : `<p class="faint">Nothing waiting.</p>`}
      <h3 style="margin:22px 0 8px">History</h3>${past.length ? past.map((a) => `<div class="act"><time>${agoText(a.created)}</time><span>${esc(a.purpose)} <span class="badge ${a.status}">${a.status}</span></span></div>`).join("") : `<p class="faint">No decisions yet.</p>`}`;
    body.onclick = (e) => { const b = e.target.closest("[data-decide]"); if (b) decideFromTicket(b); };
  } else {
    const files = await GET("/api/memory");
    const current = S.memFile || "user.md";
    const f = await GET(`/api/memory/${current}`);
    let panel = "";
    if (current === "user.md") {  // the structured view of long-term memory (wisp/memory)
      const [waiting, active, stats] = await Promise.all([GET("/api/memories?status=candidate"), GET("/api/memories"), GET("/api/memories/stats")]);
      const TRUST = { user_said: "you said it", user_confirmed: "you confirmed", inferred: "inferred", outside: "from outside content", legacy: "older memory" };
      const row = (m, wait) => `<div class="act"><span><b>m${m.id}</b> ${esc(m.content)} <span class="badge">${esc(TRUST[m.trust] || m.trust)}</span>${m.kind === "profile" ? ` <span class="badge">profile</span>` : ""}
        <span class="faint">${m.source_title ? `· from “${esc(m.source_title)}”` : ""}${m.last_used ? ` · last used ${agoText(m.last_used)}` : ""}${wait ? ` · ${esc(m.reason)}` : ""}</span></span>
        <span>${wait ? `<button data-mconfirm="${m.id}">Keep</button> ` : ""}<button data-mdel="${m.id}">${wait ? "Discard" : "Forget"}</button></span></div>`;
      const blocked = Object.entries(stats.rejected_by_reason || {});
      panel = `<h3 style="margin-bottom:6px">Waiting for your OK</h3>${waiting.length ? waiting.map((m) => row(m, true)).join("") : `<p class="faint">Nothing waiting.</p>`}
        <h3 style="margin:16px 0 6px">What ${esc(S.profile.name)} remembers (${active.length})</h3>${active.length ? active.slice(0, 60).map((m) => row(m, false)).join("") : `<p class="faint">No memories yet.</p>`}
        ${blocked.length ? `<h3 style="margin:16px 0 6px">Blocked from memory</h3>${blocked.map(([r, n]) => `<div class="act"><span>${esc(r)}</span><span class="badge">${n}</span></div>`).join("")}` : ""}
        <h3 style="margin:16px 0 6px">Edit as text</h3>`;
    }
    body.innerHTML = `<p class="faint">These files are ${esc(S.profile.name)}'s memory and personality. Edit them directly; changes apply to the next thing it does.</p>
      ${panel}<div class="chips">${files.map((x) => `<button data-mem="${x.name}" class="${x.name === current ? "on" : ""}">${esc(MEM_LABELS[x.name] || x.name)}</button>`).join("")}</div>
      <div class="mem"><textarea id="mem-text" aria-label="Memory file ${esc(current)}">${esc(f.content)}</textarea></div>
      <div class="row" style="margin-top:8px"><button class="primary" id="mem-save">Save ${esc(current)}</button></div>`;
    body.onclick = async (e) => {
      const b = e.target.closest("button");
      if (b?.dataset.mem) { S.memFile = b.dataset.mem; renderDrawer(); }
      if (b?.id === "mem-save") { await api("PUT", `/api/memory/${current}`, { content: $("#mem-text").value }); toast("Memory saved"); }
      if (b?.dataset.mconfirm) { await api("POST", `/api/memories/${b.dataset.mconfirm}/confirm`); toast("Memory kept"); renderDrawer(); }
      if (b?.dataset.mdel) { await api("DELETE", `/api/memories/${b.dataset.mdel}`); toast("Memory forgotten"); renderDrawer(); }
    };
  }
}

const MEM_LABELS = { "identity.md": "Soul · identity.md", "user.md": "Memory · user.md" };

// ------------------------------------------------------------------ onboarding
const LOOKS = [["🌀", "#5b4bff"], ["🦊", "#f07b16"], ["🌿", "#0f9d8a"], ["🐙", "#e0457b"], ["🪐", "#2f7de1"], ["🦉", "#8a4fd8"], ["🍀", "#3f8f2f"]];
const NAMES = ["Wisp", "Juniper", "Pip", "Nova", "Sable", "Fig"];
const VIBES = ["Warm and encouraging", "Straight to the point", "Playful, with a bit of wit", "Calm and thoughtful"];
function onboarding() {
  const st = { step: 0, name: NAMES[Math.floor(Math.random() * NAMES.length)], look: 0, vibe: VIBES[0], connectors: ["mail", "calendar", "shop"], tasks: ["inbox"] };
  const draw = () => {
    const [face, color] = LOOKS[st.look];
    document.documentElement.style.setProperty("--agent", color);
    const steps = [
      `<h1>Meet your agent</h1><p class="muted">Give it a name, a look and a way of talking. You can change all of this later.</p>
       <div class="avatar-pick"><span class="orb"><span>${face}</span></span><div><button class="ghost" data-a="shuffle">Try another look</button></div></div>
       <label for="ob-name">Name</label><input id="ob-name" value="${esc(st.name)}" maxlength="40">
       <p style="margin:16px 0 4px">How should it talk to you?</p>
       <div class="chips">${VIBES.map((v) => `<button data-vibe="${esc(v)}" class="${v === st.vibe ? "on" : ""}">${esc(v)}</button>`).join("")}</div>
       <input id="ob-vibe" value="${esc(st.vibe)}" aria-label="Describe its style">`,
      `<h1>Connect your stuff</h1><p class="muted">${esc(st.name)} can only reach what you connect. Reading is fine by default; sending, booking and buying always ask you first.</p>
       ${["mail", "calendar", "shop"].map((c) => `<label class="choice"><input type="checkbox" data-c="${c}" ${st.connectors.includes(c) ? "checked" : ""}><span><b>${CONNECTOR_LABEL[c]}</b><br><span class="faint">${CONN_INFO[c]}</span></span></label>`).join("")}`,
      `<h1>Hand over a first job</h1><p class="muted">Pick anything ${esc(st.name)} should start on in the background. It only messages you when there's something worth your attention.</p>
       ${[["inbox", "Watch my inbox", "Check new mail every hour and flag what matters."], ["week", "Plan my week", "Summarize the week ahead every Monday."], ["stretch", "Remind me to stretch", "A nudge every two hours."]]
        .map(([k, t, d]) => `<label class="choice"><input type="checkbox" data-t="${k}" ${st.tasks.includes(k) ? "checked" : ""}><span><b>${t}</b><br><span class="faint">${d}</span></span></label>`).join("")}`,
    ];
    modal(`<div class="onb"><div class="stepper">Step ${st.step + 1} of 3</div>${steps[st.step]}
      <div class="onb-foot"><button class="link" data-a="back" ${st.step ? "" : "hidden"}>Back</button><button class="primary" data-a="next">${st.step === 2 ? `Start with ${esc(st.name)}` : "Continue"}</button></div></div>`);
    const card = $("#modal-card");
    card.onclick = async (e) => {
      const b = e.target.closest("button");
      if (!b) return;
      if ($("#ob-name")) st.name = $("#ob-name").value.trim() || st.name;
      if ($("#ob-vibe")) st.vibe = $("#ob-vibe").value.trim() || st.vibe;
      if (b.dataset.vibe) { st.vibe = b.dataset.vibe; return draw(); }
      if (b.dataset.a === "shuffle") { st.look = (st.look + 1) % LOOKS.length; return draw(); }
      if (b.dataset.a === "back") { st.step--; return draw(); }
      if (b.dataset.a === "next") {
        if (st.step < 2) { st.step++; return draw(); }
        b.disabled = true;
        const prof = await POST("/api/onboarding", { name: st.name, avatar: face, color, vibe: st.vibe, connectors: st.connectors, starter_tasks: st.tasks });
        applyProfile(prof);
        closeModal();
        await refreshState();
        location.hash = "#/chat";
        route();
        toast(`Tap ${prof.name} any time to see its activity, plans and approvals`);
      }
    };
    card.onchange = (e) => {
      const i = e.target;
      if (i.dataset.c) st.connectors = i.checked ? [...st.connectors, i.dataset.c] : st.connectors.filter((x) => x !== i.dataset.c);
      if (i.dataset.t) st.tasks = i.checked ? [...st.tasks, i.dataset.t] : st.tasks.filter((x) => x !== i.dataset.t);
    };
  };
  draw();
}

// ------------------------------------------------------------------ live events
function connectEvents() {
  const es = new EventSource("/api/events");
  // Events missed while disconnected (sleep, backend restart) or while the window was hidden: re-sync.
  es.onopen = () => refreshState().catch(() => {});
  document.addEventListener("visibilitychange", () => { if (!document.hidden) refreshState().catch(() => {}); });
  es.onmessage = async (ev) => {
    const e = JSON.parse(ev.data);
    switch (e.type) {
      case "message":
        if (S.view === "chat" && e.message.thread_id === S.threadId) appendMessage(e.message);
        else if (e.message.role === "agent" && e.message.kind !== "notice") toast(`${S.profile.name}: ${e.message.content.slice(0, 80)}`);
        break;
      case "message_deleted": $(`[data-mid="${e.id}"]`)?.remove(); break;
      case "approval": updateTickets(e.approval); break;
      case "status":
        if (S.state) { S.state.status = e.text; S.state.busy = e.busy; }
        setStatus(e.text, e.busy);
        if (S.view === "chat") updateRunning();
        break;
      case "run":
        await refreshState();
        if (S.view === "chat") updateRunning();
        break;
      case "goals": case "jobs": if (S.view === "goals") viewGoals(); break;
      case "workflows":
        if (S.view === "workflows") { clearTimeout(connectEvents._wf); connectEvents._wf = setTimeout(renderWorkflows, 200); }
        else if (S.view === "chat") document.querySelectorAll(`[data-wf-card="${Number(e.id)}"]`).forEach(hydrateWorkflowCard);
        break;
      case "ideas": refreshState(); if (S.view === "ideas") viewIdeas(); break;
      case "feed": refreshState(); if (S.view === "feed") viewFeed(); break;
      case "artifact": if (S.view === "library") viewLibrary(); break;
      case "threads": case "profile": refreshState(); break;
      case "tasks": refreshState(); break;
      case "browser": refreshState(); break;
      case "computer": if (S.view === "settings") viewSettings(); break;
    }
    if (!$("#drawer").hidden && ["activity", "upcoming"].includes(S.drawerTab) && ["status", "tasks", "approval", "run", "reminders"].includes(e.type)) {
      clearTimeout(connectEvents._d); connectEvents._d = setTimeout(renderDrawer, 300);
    }
  };
  es.addEventListener("open", () => refreshState().catch(() => {}));
}

// ------------------------------------------------------------------ boot
$("#new-thread").onclick = async () => { const t = await POST("/api/threads", {}); await refreshState(); location.hash = `#/chat/${t.id}`; };
$("#new-space").onclick = () => { modal(`<form id="space-form" class="stack"><h2>New space</h2><label>Name<input id="space-name" maxlength="60" required placeholder="Trip to Kyoto"></label><label>Instructions<textarea id="space-instr" maxlength="4000" rows="4" placeholder="Anything your agent should always keep in mind here"></textarea></label><div class="row"><button class="primary" type="submit">Create</button><button class="link" type="button" id="space-cancel">Cancel</button></div></form>`); $("#space-cancel").onclick = closeModal; $("#space-form").onsubmit = async (e) => { e.preventDefault(); const s = await POST("/api/spaces", { name: $("#space-name").value.trim(), instructions: $("#space-instr").value }); closeModal(); await refreshState(); location.hash = `#/chat/${s.thread_id}`; }; };
$("#thread-list").addEventListener("click", async (e) => { const b = e.target.closest("[data-space-del]"); if (!b) return; e.preventDefault(); const sid = Number(b.dataset.spaceDel); const cur = S.state.threads.find((t) => t.id === S.threadId); await api("DELETE", `/api/spaces/${sid}`); toast("Space deleted"); await refreshState(); if (cur && cur.space_id === sid) location.hash = "#/chat"; });
(async function boot() {
  try { const th = localStorage.getItem("wisp-theme"); if (th) document.documentElement.dataset.theme = th; } catch {}
  await refreshState();
  connectEvents();
  await route();
  if (!S.profile.onboarded) onboarding();
  setInterval(() => { if (S.state && !S.state.busy && S.state.status === 'Idle') setStatus("Idle", false); }, 30000);
})();
