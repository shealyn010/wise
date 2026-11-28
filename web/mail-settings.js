// Mailbox credentials are write-only. Dynamic mailbox/rule text always uses textContent.
import { t } from './i18n.js';

const FIELDS = { sender: "Sender contains", domain: "Sender domain", subject: "Subject contains", keyword: "Subject or body contains" };

export async function mailSettings(container) {
  const api = async (path, method = "GET", body) => {
    const r = await fetch(path, { method, headers: { "X-Wisp": "1", "Content-Type": "application/json" }, body: body === undefined ? undefined : JSON.stringify(body) });
    if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || "Mailbox request failed");
    return r.json();
  };
  const section = document.createElement("section"); section.className = "section";
  section.innerHTML = `<h2>Mailboxes</h2><p>Bind your real inbox (read-only: nothing is marked read or deleted). New mail is stored locally and can notify you on the desktop. Use an app password (QQ/163: 授权码; Gmail: app password). Outlook personal accounts aren't supported yet.</p>
    <ul class="mute-list mail-accounts" id="mail-accounts"></ul>
    <h3 id="mail-form-title">Add mailbox</h3>
    <form class="form-grid" id="mail-form">
      <label>Label (optional)</label><input name="label" maxlength="100" autocomplete="off">
      <label>Provider</label><select name="preset"><option value="qq">QQ Mail</option><option value="163">163 Mail</option><option value="gmail">Gmail</option><option value="custom">Other (IMAP)</option></select>
      <label>Email address</label><input name="email" type="email" autocomplete="off" placeholder="you@qq.com" required>
      <label>App password</label><input name="password" type="password" autocomplete="off" placeholder="Leave blank to keep the saved one">
      <label class="custom-only">IMAP host</label><input class="custom-only" name="host" placeholder="imap.example.com">
      <label class="custom-only">IMAP port</label><input class="custom-only" name="port" type="number" min="1" max="65535" value="993">
      <label>Polling fallback (seconds)</label><input name="poll" type="number" min="30" max="3600" value="60">
      <label>Notify on new mail</label><input name="notify" type="checkbox" checked>
      <label>Smart filtering (AI decides what's worth a ping)</label><input name="triage" type="checkbox" checked>
      <span></span><div class="row"><button class="primary" name="save">Add mailbox</button><button type="button" name="cancel" hidden>Cancel edit</button></div>
    </form><p class="faint" role="status" id="mail-status"></p>
    <h3 style="margin-top:18px">Don't notify me about</h3>
    <form class="row" id="mute-form"><select name="field">${Object.entries(FIELDS).map(([k, v]) => `<option value="${k}">${v}</option>`).join("")}</select><input name="value" placeholder="e.g. newsletter@ or 促销" maxlength="200" required><button>Add rule</button></form>
    <ul class="mute-list" id="mute-list"></ul>`;
  container.append(section);
  const form = section.querySelector("#mail-form"), status = section.querySelector("#mail-status");
  let editId = null;
  const fail = (err) => { status.textContent = err.message; };
  const path = (id) => `/api/mail/accounts/${encodeURIComponent(id)}`;
  const showCustom = () => section.querySelectorAll(".custom-only").forEach((el) => (el.hidden = form.elements.preset.value !== "custom"));
  form.elements.preset.onchange = showCustom;
  const reset = () => {
    editId = null; form.reset(); form.elements.password.value = "";
    form.elements.cancel.hidden = true;
    section.querySelector("#mail-form-title").textContent = t("Add mailbox");
    form.elements.save.textContent = t("Add mailbox"); showCustom();
  };
  const button = (text, action) => {
    const el = document.createElement("button"); el.type = "button"; el.textContent = t(text);
    el.onclick = async () => {
      el.disabled = true;
      try { await action(); } catch (err) { fail(err); } finally { el.disabled = false; }
    };
    return el;
  };
  const refreshAccounts = async () => {
    const accounts = await api("/api/mail/accounts");
    const list = section.querySelector("#mail-accounts"); list.replaceChildren();
    if (!accounts.length) {
      const li = document.createElement("li"); li.textContent = t("Not bound"); list.append(li);
    }
    for (const a of accounts) {
      const li = document.createElement("li"), info = document.createElement("span");
      const identity = document.createElement("span"); identity.dataset.noI18n = "";
      identity.textContent = `${a.label ? `${a.label} · ` : ""}${a.email}`;
      const mode = document.createElement("span");
      mode.textContent = ` · ${t(a.mode === "idle" ? "Real-time push (IDLE)" : `Check every ${a.poll_seconds} seconds`)} · ${t(a.running ? "Running" : "Stopped")}${a.configured ? "" : ` · ${t("App password required")}`}`;
      info.append(identity, mode);
      const controls = document.createElement("div"); controls.className = "row";
      const notifyLabel = document.createElement("label"), notify = document.createElement("input");
      notify.type = "checkbox"; notify.checked = a.notify;
      notifyLabel.append(notify, document.createTextNode(t("Notify on new mail")));
      notify.onchange = async () => {
        notify.disabled = true;
        try { await api(path(a.id), "PUT", { notify: notify.checked }); await refreshAccounts(); }
        catch (err) { notify.checked = a.notify; fail(err); }
        finally { notify.disabled = false; }
      };
      controls.append(notifyLabel,
        button("Edit mailbox", () => {
          editId = a.id;
          const f = form.elements;
          f.label.value = a.label; f.preset.value = a.preset; f.email.value = a.email;
          f.host.value = a.host; f.port.value = a.port; f.poll.value = a.poll_seconds;
          f.notify.checked = a.notify; f.triage.checked = a.triage; f.password.value = "";
          f.cancel.hidden = false; f.save.textContent = t("Save mailbox");
          section.querySelector("#mail-form-title").textContent = t("Edit mailbox"); showCustom();
        }),
        button("Test login", async () => {
          status.textContent = t("Testing…"); await api(`${path(a.id)}/test`, "POST", {});
          status.textContent = t("Login works."); await refreshAccounts();
        }),
        button("Unbind", async () => {
          if (!confirm(t("Unbind this mailbox? Mail already synced stays."))) return;
          await api(path(a.id), "DELETE"); if (editId === a.id) reset(); await refreshAccounts();
        }));
      li.append(info, controls); list.append(li);
    }
  };
  const refreshMutes = async () => {
    const list = section.querySelector("#mute-list"); list.replaceChildren();
    for (const r of await api("/api/mail/mutes")) {
      const li = document.createElement("li"), text = document.createElement("span");
      text.dataset.noI18n = ""; text.textContent = `${t(FIELDS[r.field] || r.field)}: ${r.value}`;
      li.append(text, button("Remove", async () => { await api(`/api/mail/mutes/${r.id}`, "DELETE"); await refreshMutes(); }));
      list.append(li);
    }
  };
  form.onsubmit = async (e) => {
    e.preventDefault(); const f = form.elements;
    const data = { label: f.label.value.trim(), preset: f.preset.value, email: f.email.value.trim(), poll_seconds: Number(f.poll.value), notify: f.notify.checked, triage: f.triage.checked };
    if (f.preset.value === "custom") { data.host = f.host.value.trim(); data.port = Number(f.port.value); }
    if (f.password.value) data.password = f.password.value;
    f.save.disabled = true;
    try {
      await api(editId ? path(editId) : "/api/mail/accounts", editId ? "PUT" : "POST", data);
      reset(); status.textContent = t("Mailbox saved."); await refreshAccounts();
    } catch (err) { fail(err); } finally { f.save.disabled = false; }
  };
  form.elements.cancel.onclick = reset;
  section.querySelector("#mute-form").onsubmit = async (e) => {
    e.preventDefault(); const f = e.target.elements;
    try { await api("/api/mail/mutes", "POST", { field: f.field.value, value: f.value.value.trim() }); f.value.value = ""; await refreshMutes(); }
    catch (err) { fail(err); }
  };
  reset();
  await Promise.all([refreshAccounts(), refreshMutes()]);
  // Refresh negotiated IDLE mode without overwriting the form while the user is typing.
  const updateStatus = async () => {
    if (!section.isConnected) return;
    try { await refreshAccounts(); } catch (err) { fail(err); }
    if (section.isConnected) setTimeout(updateStatus, 10000);
  };
  setTimeout(updateStatus, 3000);
}
