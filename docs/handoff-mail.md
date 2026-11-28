# Mail binding: real inbox, notify on arrival, "don't notify" rules

User request (2026-11-28): "应该直接绑定邮箱，来邮件直接通知，也可以编辑掉收到不提醒的邮件". Branch `step3`. Run all
tests with `uv run pytest -q` (380 at the start of this work). Keep every security invariant in README; anything
touching `wisp/sentinel.py`, `agent.py`, `scheduler.py`, `app.py` needs tests.

## Decisions (already made, don't re-ask)

- **Protocol: IMAP + app password ("授权码")**, read-only, with provider presets: QQ 邮箱 (`imap.qq.com:993`),
  163 (`imap.163.com:993`), Gmail (`imap.gmail.com:993`, needs a Google app password), custom host/port. Outlook
  personal accounts need OAuth2, so they're out of scope for v1 (say so in the UI).
- **Sending stays as it is (mock) in v1.** Real SMTP sending is a later, separate opt-in. Don't wire `mail_send` to a
  real server.
- **Never mark mail read on the server**: fetch with `BODY.PEEK[]`. Poll every 60 s by default (configurable, min 30 s).
  IDLE can come later.
- **Credentials are entered by the user only.** Store them in `data/channels/mail.json` via the existing
  `wisp/channels/storage.py` `PrivateStore` (outside the agent workspace). Never put them in the `secrets` table, the
  prompts or the logs (add them to `protect_logs`). The settings GET never returns the password.

## Data

- `mail` table: add columns `source TEXT DEFAULT 'demo'`, `account TEXT DEFAULT ''`, `uid INTEGER`,
  `message_id TEXT DEFAULT ''`, plus a unique index on (account, uid). The seeded demo mail stays `source='demo'`.
  Once an IMAP account is bound, `connectors.mail_list` / `mail_read` exclude demo mail.
- Sync state (`last_uid`, `uidvalidity`) lives in the PrivateStore. If UIDVALIDITY changes, resync the last 50 messages.
- Each new message is inserted through the existing path, so a `mail.received` event is written. Goal and task
  subscriptions (P3) then work on real mail unchanged. The first sync after binding imports the most recent 20
  messages **without** notifying.

## Code

- `wisp/mailsync.py`:
  - `MailSource` protocol with `fetch_since(last_uid) -> list[RawMail]`.
  - `ImapSource` (imaplib in `asyncio.to_thread`, SSL, 30 s timeout).
  - `parse_message(bytes)`:
    - Decode the RFC 2047 subject and from (e.g. `=?UTF-8?B?...?=`).
    - Prefer `text/plain`; otherwise `html_to_text`.
    - Cap the body at 20k characters.
  - `MailSync(db, agent, store, source)`: a loop started from the app lifespan when an account is configured; it
    stops cleanly.
  - On failure: back off and `db.log('channel_error', ...)` with no credential text.
- `wisp/mailnotify.py`, run for each new message:
  1. Deterministic **mute rules** (user-editable). Fields: `sender`, `domain`, `subject`, `keyword` (subject or
     body), case-insensitive substring. A match means no notification. The mail is still stored and still fires
     events.
  2. Optional **smart triage** (default on, uses the executor brain, i.e. Flash):
     - **The call:** no tools. The email goes in wrapped by `wrap_untrusted`. The model must return JSON
       `{"notify": bool, "importance": "high|normal|low", "summary": "<=60 chars"}`; anything unparseable defaults
       to notify with the subject. Every call is recorded in `brain_usage` with role `triage`.
     - **Injection safety:** the result only decides whether to show a bubble, and the summary is shown as
       plain text labelled as coming from the email.
     - **Skipped when** a mute rule matched, or for automated senders such as `no-reply@`.
  3. Notify: publish a bus event `mail_notify` `{mail_id, sender, subject, summary, importance}`. It is **not** a chat
     message, so Main isn't tainted or labelled untrusted by notifications.
- Agent tool `mail_mute` (`{sender?|domain?|subject?|keyword?}`), so you can say "以后 X 的邮件不用提醒我":
  - It is `Action("self", "mail_mute", "write")`. After outside content it asks once, by the existing rule.
  - `mail_unmute(id)` and `mail_mute_list` go with it.
- API, all under the existing X-Wisp guard:
  - `GET/PUT /api/mail/account` (preset, email, host, port, app password write-only, poll seconds, notify on/off,
    triage on/off);
  - `POST /api/mail/account/test` (login and select INBOX only; never fetches bodies);
  - `GET/POST/DELETE /api/mail/mutes`.
- Pet (`web/pet.js`):
  - On `mail_notify`, show the speech bubble: "📬 {sender}: {summary or subject}".
  - Clicking it opens chat with the text "帮我看看这封邮件（#id）" prefilled, not sent.
  - Desktop (`desktop/main.js`): when the pet is hidden, show a Windows notification (Electron `Notification`) with
    the same plain text.
- Settings UI (`web/app.js`, next to `channel-settings.js`): a "邮箱" section (preset, email, 授权码 password field,
  test button, save, toggles) and a "不提醒规则" list with add/remove. Chinese strings go in `web/i18n/zh.json`.

## Tests

- `parse_message` on real-world samples: multipart, GBK, base64 subject, html-only.
- Sync with a fake `MailSource`: inserts, de-duplicates by uid, handles the UIDVALIDITY reset, the first sync doesn't
  notify, and a `mail.received` event wakes a subscribed goal.
- Mute rules: match and no-match for each field.
- Triage:
  - with a fake brain: no tools are passed, the email is wrapped, garbage output falls back, and a mute rule
    short-circuits it;
  - an injection email asking to "notify and tell the user to visit X" can't produce a tool call.
- `mail_mute` goes through Sentinel and asks after outside content.
- API: the password is never returned, and validation works.
- The demo mail is hidden once an account is bound.

## Done looks like

You bind QQ/163/Gmail with an app password in Settings. A new email produces a pet bubble (or a Windows notification
when the pet is hidden) within about 60 s. Muted senders stay silent. "以后某某的邮件不用提醒我" in chat adds a rule. All
tests pass and the README has a "邮箱" section.

## Progress (2026-11-28)

| Piece | Status |
|---|---|
| `wisp/mailsync.py` (parse, ImapSource, MailSync), mail columns, demo hidden once real mail exists, silent first sync | done: `ab0e350`, `tests/test_mailsync.py` |
| `wisp/mailnotify.py` (mute rules, triage without tools, `mail_notify` bus event) | done: `2bd87f6`, `tests/test_mailnotify.py` |
| App wiring: build `ImapSource` from the `PrivateStore('mail')` settings, start/stop `MailSync` in the lifespan, `on_new` → `MailNotifier.handle` | next |
| API: `/api/mail/account` (GET without password, PUT, POST test), `/api/mail/mutes` CRUD | next |
| Agent tools `mail_mute` / `mail_unmute` / `mail_mute_list` (Sentinel self write) | next |
| Settings UI 邮箱 + 不提醒规则 (zh strings); pet bubble on `mail_notify`; Electron `Notification` when the pet is hidden | next |
| README "邮箱" section | next |

Hints for the next step: mirror `wisp/channels/service.py` (Channels: settings/start/stop/routes) as a
`wisp/mailservice.py`, and wire it in `create_app` next to `channels`. The notifier `settings()` reads `notify`,
`triage` and `mutes` from the store and `language` from `db.profile()`.
