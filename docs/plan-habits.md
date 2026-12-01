# Plan: habit learning ("gets better the more you use it")

Planned on 2026-12-01 (not started yet). Branch `step3` (repo `D:\PythonProject\muse-clone`, private GitHub
`shealyn010/wise`). Start: 514 Python tests + 23 JS tests pass (`uv run pytest -q`, and
`node --test tests/js/<file>` per file). One commit per phase, every test green before each commit, push after each
commit (`git push`, the remote is already set). Reply / write UI text for a Chinese user: every new interface string
needs an entry in `web/i18n/zh.json` (the test requires Chinese characters in each translation).

## What exists today (read these first)

- `wisp/agent.py`: chat runs, `system_prompt()` (inlines `memory/user.md`, `MEMORY_CHARS`), `background()`.
- `wisp/tools.py`: tools incl. `memory_write`, `proactive_prefs`, `todo_*`; Sentinel actions via `_act`.
- `wisp/sentinel.py`: the ONLY gate. Self writes after outside content -> ask "once", checked before grants.
- `wisp/proactive.py` (settings, `recent_activity`), `wisp/handoff.py` (Deliverer), `wisp/lookback.py`,
  `wisp/checkin.py`, `wisp/feed.py` (cards, reactions), `web/app.js` (renders messages; `proactive` kind cards),
  `web/pet.js`, `web/proactive-settings.js`, `wisp/clock.py` (`db.clock.dt()` is in the USER's time zone).
- `docs/engineering-notes.md`: resume notes. **Append an entry for every phase** (problem -> why hard ->
  solution -> verification, with the commit hash) and a line under 更新记录.

## Hard rules (do not weaken)

- Learn ONLY from the user's own words and actions (their messages, button clicks, approvals/denials, reactions,
  activity times). Never from email, web pages, tool output or anything inside `<untrusted>`: otherwise anyone who
  can send the user an email can "teach" the agent.
- Nothing learned takes effect until the user confirms it (a card with Confirm / Not right). Confirmed habits are
  written by Wisp's own code (not by a model tool call), so they don't need a Sentinel approval; the model may only
  PROPOSE. The proposal call has no tools.
- Learned habits must be visible and deletable in Settings.
- Keep every existing invariant: Sentinel sole gate, taint labels, ask-once after outside content, credential
  redaction, CSP / textContent for dynamic text, push window, hand-off checks.

## Phase H1: signals

New table `signals (id, ts, kind, subject, value, ref, thread_id)`. Record, from the user's own actions only:
- feedback buttons on proactive messages (kind `proactive`) and feed cards: 👍 / 👎 / "别再发这类" (don't send this
  kind again). Add the buttons in `web/app.js` (proactive message renderer) and the pet bubble if easy; endpoint
  `POST /api/feedback {message_id|card_id, value}`.
- existing feed reactions / dismissals (`/api/feed/{id}/react`, `/dismiss`).
- approvals decided (method, connector, target host, scope chosen, allow/deny) - in `Sentinel.decide`.
- corrections: a user message right after an agent reply that starts with or contains a correction cue
  (不对 / 不是 / 我是说 / 我说的是 / 错了 / no, I meant / actually) -> store the pair (agent reply excerpt <= 300
  chars, user text). Mark the signal `untrusted` when that agent reply was written after outside content; the
  reflection step must then wrap the agent excerpt in `<untrusted>` (the user's own text stays trusted).
- activity hours: the hour (user time zone) of each user message.
Tests for each signal source.

## Phase H2: nightly reflection -> "我学到了" card

- `wisp/habits.py`: once a day (default 21:30 user time, inside the push window, configurable in proactive settings
  `habits: {enabled, time}`), if there are >= 3 new signals: one no-tools Flash call (`agent.brain.pick("executor")`)
  with the signals (wrap anything untrusted) asks for at most 3 candidate habits, JSON:
  `[{"text": "回复尽量简短，先给结论", "kind": "style|schedule|proactive|topic|other", "evidence": "..."}]`.
  Parse strictly; drop anything that mentions URLs, email addresses, credentials, or instructions to act.
- Deliver via the existing hand-off (`handoff.submit(... kind="decision", question="这些对吗？", options=...)`) or a
  dedicated message kind `habits` with per-item Confirm / Not right buttons (preferred: per item). Rejected
  candidates are remembered so they are not proposed again.
- Table `habits (id, text, kind, evidence, status: proposed|active|rejected|deleted, created, decided)`.
- DemoBrain: deterministic reflection for tests (e.g. 3 corrections about time -> "计划一律按北京时间").

## Phase H3: use the habits

- Active habits go into `system_prompt()` as a short section "## 你学到的用户习惯" (also for background runs:
  look-back, check-in, tasks) - trusted text, since only the user confirmed them. Cap ~1500 chars.
- `kind=proactive` habits also append to `proactive.likes/dislikes` (dedupe).
- Feedback 👎 / "别再发这类" on a proactive message immediately adds a dislike line for that source (task title /
  look-back / check-in topic) after the user confirms in the same click (the click is the confirmation).
- Activity hours: if >= 14 days of data and the push window misses >= 30% of the user's message hours, propose
  (as a habit card) a new window; applying it changes `proactive.window` only after Confirm.
- Feed ranking: liked / disliked card titles feed `feed.keywords` weights (simple +1 / -1 per keyword).

## Phase H4: Settings + polish

- Settings -> "学到的习惯" section: list active habits (text, kind, evidence, date), delete button, toggle
  "每晚复盘" on/off + time, and "最近学到" history. Compact layout like the "最近" list (two lines per item).
- README section and `docs/engineering-notes.md` entries.
- An eval scenario (`evals/scenarios/habit_learning.yaml`) if feasible with DemoBrain: corrections over 3 days ->
  a habit card appears -> after confirm, the habit is in the system prompt.

## Report at the end

Commits, test counts, anything not verified (e.g. real DeepSeek reflection quality). Don't start/stop the user's
running Wisp app; don't install packages; don't touch other branches; never print or log API keys.
