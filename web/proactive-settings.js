// Proactive settings: look-back, check-in times, push window, preferences; and what recent hand-offs did.
// Dynamic text (titles, reasons, preferences) always goes through textContent / value.
import { t } from './i18n.js';

export async function proactiveSettings(after) {
  const api = async (path, method = "GET", body) => {
    const r = await fetch(path, { method, headers: { "X-Wisp": "1", "Content-Type": "application/json" }, body: body === undefined ? undefined : JSON.stringify(body) });
    if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || "Request failed");
    return r.json();
  };
  const s = await api("/api/proactive");
  setTimeZone((await api("/api/timezones")).current);
  const section = document.createElement("section"); section.className = "section";
  section.innerHTML = `<h2>Speaking up on its own</h2>
    <p>Background work is checked against what's true now before it reaches you: if the reason is gone or you already know, it stays quiet. Things it may do without asking are your standing permissions under Permissions.</p>
    <form class="form-grid" id="pro-form">
      <label for="pro-lookback">Look back over finished chats</label><input id="pro-lookback" type="checkbox">
      <span>Check-ins at</span><div class="row" id="pro-looks"></div>
      <span>Only message me between</span><div class="row"><input type="time" id="pro-from" aria-label="From"><span>–</span><input type="time" id="pro-to" aria-label="To"></div>
      <label for="pro-likes">Bring up</label><textarea id="pro-likes" rows="2" maxlength="600" placeholder="e.g. replies I'm waiting for, price drops on my watchlist"></textarea>
      <label for="pro-dislikes">Don't bring up</label><textarea id="pro-dislikes" rows="2" maxlength="600" placeholder="e.g. weather, newsletters"></textarea>
      <span></span><div class="row"><button class="primary">Save</button><span class="faint" role="status" id="pro-status"></span></div>
    </form>
    <h3 style="margin-top:18px">Recently</h3><ul class="recent-list" id="pro-recent"></ul>
    <button type="button" class="link" id="pro-more" hidden>Show more</button>`;
  after.after(section);
  const $ = (q) => section.querySelector(q);
  const looks = $("#pro-looks");
  for (let i = 0; i < Math.min(6, Math.max(3, s.looks.length)); i++) {  // never drop saved times on save
    const input = document.createElement("input"); input.type = "time"; input.value = s.looks[i] || "";
    input.setAttribute("aria-label", `Check-in ${i + 1}`); looks.append(input);
  }
  $("#pro-lookback").checked = s.lookback;
  [$("#pro-from").value, $("#pro-to").value] = s.window;
  $("#pro-likes").value = s.likes; $("#pro-dislikes").value = s.dislikes;
  $("#pro-form").onsubmit = async (e) => {
    e.preventDefault();
    try {
      await api("/api/proactive", "PUT", {
        lookback: $("#pro-lookback").checked, window: [$("#pro-from").value, $("#pro-to").value],
        looks: [...looks.querySelectorAll("input")].map((x) => x.value).filter(Boolean),
        likes: $("#pro-likes").value, dislikes: $("#pro-dislikes").value });
      $("#pro-status").textContent = "Saved";
    } catch (err) { $("#pro-status").textContent = err.message; }
  };
  // Everything the background side did, including the times it chose to stay quiet (so silence is visible).
  const list = $("#pro-recent"), more = $("#pro-more");
  const rows = await api("/api/proactive/recent");
  if (!rows.length) { const li = document.createElement("li"); li.textContent = "Nothing yet."; list.append(li); }
  rows.forEach((r, i) => { const li = recentItem(r); li.hidden = i >= SHOWN; list.append(li); });
  more.hidden = rows.length <= SHOWN;
  more.onclick = () => {
    const open = more.textContent === t("Show less");
    [...list.children].forEach((li, i) => { li.hidden = open && i >= SHOWN; });
    more.textContent = t(open ? "Show more" : "Show less");
  };
  await habitSettings(section, api, s);
}

// "Learned habits": what it learned from your own corrections and clicks; only what you confirmed is used.
async function habitSettings(after, api, s) {
  const section = document.createElement("section"); section.className = "section";
  section.innerHTML = `<h2>Learned habits</h2>
    <p>It learns only from your own words and clicks (corrections, 👍/👎 on its messages, your approvals, when you're active), never from emails or web pages. Nothing is used until you confirm it.</p>
    <div class="row"><label class="row"><input type="checkbox" id="hb-on"> Reflect once a day at</label><input type="time" id="hb-time" aria-label="Reflection time">
      <button type="button" class="ghost" id="hb-now">Reflect now</button><span class="faint" role="status" id="hb-status"></span></div>
    <ul class="recent-list" id="hb-list" style="margin-top:10px"></ul>`;
  after.after(section);
  const $ = (q) => section.querySelector(q);
  $("#hb-on").checked = s.habits; $("#hb-time").value = s.habit_time;
  const save = async () => {
    try { await api("/api/proactive", "PUT", { habits: $("#hb-on").checked, habit_time: $("#hb-time").value || "21:30" }); $("#hb-status").textContent = t("Saved"); }
    catch (err) { $("#hb-status").textContent = err.message; }
  };
  $("#hb-on").onchange = save; $("#hb-time").onchange = save;
  const render = async () => {
    const list = $("#hb-list"); list.replaceChildren();
    const rows = await api("/api/habits");
    if (!rows.length) { const li = document.createElement("li"); li.textContent = t("Nothing learned yet."); list.append(li); }
    for (const h of rows) {
      const li = document.createElement("li"), head = document.createElement("div"); head.className = "recent-head";
      const text = document.createElement("span"); text.className = "title"; text.textContent = h.text;
      const state = document.createElement("span"); state.className = "kind"; state.textContent = t(h.status === "active" ? "In use" : "Waiting for you");
      head.append(state, text);
      const actions = document.createElement("span"); actions.style.marginLeft = "auto";
      const mk = (label, fn, cls = "link") => { const b = document.createElement("button"); b.type = "button"; b.className = cls; b.textContent = t(label); b.onclick = async () => { await fn(); render(); }; return b; };
      if (h.status === "proposed") actions.append(mk("Right", () => api(`/api/habits/${h.id}`, "POST", { confirm: true }), "ghost"), mk("Not right", () => api(`/api/habits/${h.id}`, "POST", { confirm: false })));
      else actions.append(mk("Delete", () => api(`/api/habits/${h.id}`, "DELETE")));
      head.append(actions); li.append(head);
      if (h.evidence) { const d = document.createElement("div"); d.className = "recent-detail"; d.textContent = h.evidence; d.title = h.evidence; li.append(d); }
      list.append(li);
    }
  };
  $("#hb-now").onclick = async () => {
    $("#hb-status").textContent = t("Reflecting…");
    try { const r = await api("/api/habits/reflect", "POST", {}); $("#hb-status").textContent = r.proposed ? t(`${r.proposed} new — confirm them in the chat`) : t("Nothing new to learn yet"); }
    catch (err) { $("#hb-status").textContent = err.message; }
    render();
  };
  await render();
}

const SHOWN = 5;
export const KIND = { checkin: "Check-in", lookback: "Look-back", task: "Background task", sent: "Sent to you",
                      waiting: "Waiting", quiet: "Kept quiet" };

// Two compact lines: "time  kind  title" and a one-line detail (full text on hover).
// The user's time zone (Settings) for displayed times; set by whoever loads the profile.
let timeZone = "";
export function setTimeZone(tz) { timeZone = tz || ""; }

export function recentItem(r) {
  const li = document.createElement("li");
  const head = document.createElement("div"); head.className = "recent-head";
  const when = document.createElement("span"); when.className = "when";
  when.textContent = new Date(r.ts * 1000).toLocaleString([], { month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit", ...(timeZone ? { timeZone } : {}) });
  const kind = document.createElement("span"); kind.className = "kind"; kind.textContent = t(KIND[r.kind] || r.kind);
  const title = document.createElement("span"); title.className = "title"; title.textContent = t(r.title || "");
  head.append(when, kind, title);
  li.append(head);
  if (r.detail) {
    const d = document.createElement("div"); d.className = "recent-detail"; d.dataset.noI18n = "";
    d.textContent = t(r.detail); d.title = d.textContent; li.append(d);
  }
  return li;
}
