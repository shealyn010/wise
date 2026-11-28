// Settings: bind a real mailbox (read-only IMAP) and edit "don't notify" rules. The app password is write-only:
// the server never sends it back, so the field always starts empty.
const FIELDS = { sender: "Sender contains", domain: "Sender domain", subject: "Subject contains", keyword: "Subject or body contains" };

export async function mailSettings(container) {
  const api = async (path, method = "GET", body) => {
    const r = await fetch(path, { method, headers: { "X-Wisp": "1", "Content-Type": "application/json" }, body: body === undefined ? undefined : JSON.stringify(body) });
    if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || "Mailbox request failed");
    return r.json();
  };
  const section = document.createElement("section"); section.className = "section";
  section.innerHTML = `<h2>Mailbox</h2><p>Bind your real inbox (read-only: nothing is marked read or deleted). New mail is stored locally and can notify you on the desktop. Use an app password (QQ/163: 授权码; Gmail: app password). Outlook personal accounts aren't supported yet.</p>
    <form class="form-grid" id="mail-form">
      <label>Provider</label><select name="preset"><option value="qq">QQ Mail</option><option value="163">163 Mail</option><option value="gmail">Gmail</option><option value="custom">Other (IMAP)</option></select>
      <label>Email address</label><input name="email" type="email" autocomplete="off" placeholder="you@qq.com">
      <label>App password</label><input name="password" type="password" autocomplete="off" placeholder="Leave blank to keep the saved one">
      <label class="custom-only">IMAP host</label><input class="custom-only" name="host" placeholder="imap.example.com">
      <label class="custom-only">IMAP port</label><input class="custom-only" name="port" type="number" value="993">
      <label>Check every (seconds)</label><input name="poll" type="number" min="30" max="3600" value="60">
      <label>Notify on new mail</label><input name="notify" type="checkbox">
      <label>Smart filtering (AI decides what's worth a ping)</label><input name="triage" type="checkbox">
      <span></span><div class="row"><button class="primary">Save mailbox</button><button type="button" name="test">Test login</button><button type="button" name="remove">Unbind</button></div>
    </form><p class="faint" role="status" id="mail-status"></p>
    <h3 style="margin-top:18px">Don't notify me about</h3>
    <form class="row" id="mute-form"><select name="field">${Object.entries(FIELDS).map(([k, v]) => `<option value="${k}">${v}</option>`).join("")}</select><input name="value" placeholder="e.g. newsletter@ or 促销" maxlength="200" required><button>Add rule</button></form>
    <ul class="mute-list" id="mute-list"></ul>`;
  container.append(section);
  const form = section.querySelector("#mail-form"), status = section.querySelector("#mail-status");
  const showCustom = () => section.querySelectorAll(".custom-only").forEach((el) => (el.hidden = form.elements.preset.value !== "custom"));
  form.elements.preset.onchange = showCustom;
  const refresh = async () => {
    const a = await api("/api/mail/account");
    form.elements.preset.value = a.preset; form.elements.email.value = a.email; form.elements.host.value = a.host || "";
    form.elements.port.value = a.port || 993; form.elements.poll.value = a.poll_seconds; form.elements.notify.checked = a.notify; form.elements.triage.checked = a.triage;
    status.textContent = a.configured ? `Bound · ${a.mode === "idle" ? "Real-time push (IDLE)" : `Check every ${a.poll_seconds} seconds`}${a.running ? " · checking for new mail" : ""}` : "Not bound";
    showCustom();
    const list = section.querySelector("#mute-list"); list.replaceChildren();
    for (const r of await api("/api/mail/mutes")) {
      const li = document.createElement("li");
      const text = document.createElement("span"); text.textContent = `${FIELDS[r.field] || r.field}: ${r.value}`;
      const del = document.createElement("button"); del.className = "link"; del.textContent = "Remove";
      del.onclick = async () => { await api(`/api/mail/mutes/${r.id}`, "DELETE"); refresh(); };
      li.append(text, del); list.append(li);
    }
  };
  form.onsubmit = async (e) => {
    e.preventDefault();
    const f = form.elements;
    const data = { preset: f.preset.value, email: f.email.value.trim(), poll_seconds: Number(f.poll.value), notify: f.notify.checked, triage: f.triage.checked };
    if (f.preset.value === "custom") { data.host = f.host.value.trim(); data.port = Number(f.port.value); }
    if (f.password.value) data.password = f.password.value;
    try { await api("/api/mail/account", "PUT", data); f.password.value = ""; await refresh(); } catch (err) { status.textContent = err.message; }
  };
  form.elements.test.onclick = async () => { status.textContent = "Testing…"; try { await api("/api/mail/account/test", "POST", {}); status.textContent = "Login works."; } catch (err) { status.textContent = err.message; } };
  form.elements.remove.onclick = async () => { if (!confirm("Unbind this mailbox? Mail already synced stays.")) return; await api("/api/mail/account", "DELETE"); refresh(); };
  section.querySelector("#mute-form").onsubmit = async (e) => {
    e.preventDefault(); const f = e.target.elements;
    try { await api("/api/mail/mutes", "POST", { field: f.field.value, value: f.value.value.trim() }); f.value.value = ""; refresh(); } catch (err) { status.textContent = err.message; }
  };
  await refresh();
}
