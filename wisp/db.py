"""SQLite storage. One file per agent: the "system of record" for everything the user puts in."""
from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from typing import Any

from .clock import Clock, RealClock

SCHEMA = """
CREATE TABLE IF NOT EXISTS profile (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    name TEXT NOT NULL DEFAULT 'Wisp',
    avatar TEXT NOT NULL DEFAULT '🌀',
    color TEXT NOT NULL DEFAULT '#7c5cff',
    vibe TEXT NOT NULL DEFAULT 'Warm, concise and a little playful.',
    proactivity TEXT NOT NULL DEFAULT 'normal',
    onboarded INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS threads (
    id INTEGER PRIMARY KEY, title TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'side',
    archived INTEGER NOT NULL DEFAULT 0, tainted INTEGER NOT NULL DEFAULT 0, untrusted INTEGER NOT NULL DEFAULT 0,
    created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY, thread_id INTEGER NOT NULL, role TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'text', content TEXT NOT NULL DEFAULT '',
    meta TEXT NOT NULL DEFAULT '{}', created REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_messages_thread ON messages(thread_id, id);
CREATE TABLE IF NOT EXISTS goals (
    id INTEGER PRIMARY KEY, parent_id INTEGER, title TEXT NOT NULL, notes TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT 'Personal', status TEXT NOT NULL DEFAULT 'active',
    position INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL, completed REAL
);
CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY, goal_id INTEGER, title TEXT NOT NULL, instruction TEXT NOT NULL,
    interval_minutes INTEGER NOT NULL, next_run REAL NOT NULL, enabled INTEGER NOT NULL DEFAULT 1,
    last_result TEXT NOT NULL DEFAULT '', created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS task_runs (
    id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL, started REAL NOT NULL, finished REAL,
    status TEXT NOT NULL DEFAULT 'running', summary TEXT NOT NULL DEFAULT '', surfaced INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS ideas (
    id INTEGER PRIMARY KEY, title TEXT NOT NULL, body TEXT NOT NULL DEFAULT '', prompt TEXT NOT NULL,
    goal_id INTEGER, source TEXT NOT NULL DEFAULT 'agent', status TEXT NOT NULL DEFAULT 'new',
    feedback TEXT, created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS activity (
    id INTEGER PRIMARY KEY, ts REAL NOT NULL, run_id TEXT, kind TEXT NOT NULL,
    summary TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS approvals (
    id INTEGER PRIMARY KEY, created REAL NOT NULL, run_id TEXT, task_id INTEGER, thread_id INTEGER,
    connector TEXT NOT NULL, method TEXT NOT NULL, action_class TEXT NOT NULL, target TEXT NOT NULL DEFAULT '',
    purpose TEXT NOT NULL DEFAULT '', reason TEXT NOT NULL DEFAULT '', params TEXT NOT NULL DEFAULT '{}', options TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'pending', grant_scope TEXT, decided REAL
);
CREATE TABLE IF NOT EXISTS grants (
    id INTEGER PRIMARY KEY, connector TEXT NOT NULL, method TEXT NOT NULL, target TEXT NOT NULL DEFAULT '*',
    scope TEXT NOT NULL, task_id INTEGER, run_id TEXT, expires REAL, created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS policies (
    connector TEXT NOT NULL, action_class TEXT NOT NULL, mode TEXT NOT NULL,
    PRIMARY KEY (connector, action_class)
);
CREATE TABLE IF NOT EXISTS artifacts (
    id INTEGER PRIMARY KEY, title TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'html', content TEXT NOT NULL,
    thread_id INTEGER, created REAL NOT NULL, updated REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS secrets (
    name TEXT PRIMARY KEY, value TEXT NOT NULL, host TEXT NOT NULL DEFAULT '', created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS connections (
    id TEXT PRIMARY KEY, connected INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS mail (
    id INTEGER PRIMARY KEY, folder TEXT NOT NULL DEFAULT 'inbox', sender TEXT NOT NULL, recipient TEXT NOT NULL,
    subject TEXT NOT NULL, body TEXT NOT NULL, ts REAL NOT NULL, unread INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS calendar (
    id INTEGER PRIMARY KEY, title TEXT NOT NULL, start TEXT NOT NULL, end TEXT NOT NULL, location TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY, merchant TEXT NOT NULL, item TEXT NOT NULL, qty INTEGER NOT NULL,
    amount REAL NOT NULL, card TEXT NOT NULL, created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS feed (
    id INTEGER PRIMARY KEY, kind TEXT NOT NULL DEFAULT 'update', title TEXT NOT NULL, body TEXT NOT NULL DEFAULT '',
    why TEXT NOT NULL DEFAULT '', prompt TEXT NOT NULL DEFAULT '', source_key TEXT NOT NULL UNIQUE,
    untrusted INTEGER NOT NULL DEFAULT 0, reaction INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'new',
    score REAL NOT NULL DEFAULT 0, created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS goal_log (
    id INTEGER PRIMARY KEY, goal_id INTEGER NOT NULL, ts REAL NOT NULL, run_id TEXT, kind TEXT NOT NULL,
    text TEXT NOT NULL DEFAULT '', untrusted INTEGER NOT NULL DEFAULT 0, tainted INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_goal_log_goal ON goal_log(goal_id, id);
CREATE TABLE IF NOT EXISTS goal_runs (
    id INTEGER PRIMARY KEY, goal_id INTEGER NOT NULL, run_id TEXT, trigger TEXT NOT NULL DEFAULT 'schedule',
    started REAL NOT NULL, finished REAL, status TEXT NOT NULL DEFAULT 'running', summary TEXT NOT NULL DEFAULT '',
    steps INTEGER NOT NULL DEFAULT 0, tokens INTEGER NOT NULL DEFAULT 0, untrusted INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS thread_summaries (
    thread_id INTEGER PRIMARY KEY, upto_id INTEGER NOT NULL, trusted_summary TEXT NOT NULL DEFAULT '',
    untrusted_summary TEXT NOT NULL DEFAULT '', tainted INTEGER NOT NULL DEFAULT 0,
    untrusted INTEGER NOT NULL DEFAULT 0, updated REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS domain_events (
    id INTEGER PRIMARY KEY, kind TEXT NOT NULL, ref_id INTEGER, ts REAL NOT NULL, processed INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS subscriptions (
    id INTEGER PRIMARY KEY, owner_kind TEXT NOT NULL, owner_id INTEGER NOT NULL, event TEXT NOT NULL,
    match_sender TEXT NOT NULL DEFAULT '', match_keywords TEXT NOT NULL DEFAULT '',
    debounce_seconds INTEGER NOT NULL DEFAULT 1800, last_fired REAL, created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS brain_usage (
    id INTEGER PRIMARY KEY, ts REAL NOT NULL, run_id TEXT, thread_id INTEGER, task_id INTEGER, goal_id INTEGER,
    step INTEGER NOT NULL DEFAULT 0, role TEXT NOT NULL, brain TEXT NOT NULL, prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0, escalated INTEGER NOT NULL DEFAULT 0, reason TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ix_brain_usage_run ON brain_usage(run_id);
-- The agent's avatar. Rows are candidates; profile.avatar_id says which one is live (NULL = the emoji).
CREATE TABLE IF NOT EXISTS avatars (
    id INTEGER PRIMARY KEY, kind TEXT NOT NULL, mime TEXT NOT NULL, content TEXT NOT NULL,
    prompt TEXT NOT NULL DEFAULT '', parent_id INTEGER, untrusted INTEGER NOT NULL DEFAULT 0,
    source TEXT NOT NULL DEFAULT 'agent', created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS spaces (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL, instructions TEXT NOT NULL DEFAULT '', created REAL NOT NULL
);
-- Proactive hand-offs: a finished background piece + the facts it relied on (refs: {ref: view when prepared}).
CREATE TABLE IF NOT EXISTS handoffs (
    id INTEGER PRIMARY KEY, origin TEXT NOT NULL, origin_id INTEGER, title TEXT NOT NULL DEFAULT '',
    artifact TEXT NOT NULL, question TEXT NOT NULL DEFAULT '', options TEXT NOT NULL DEFAULT '[]',
    kind TEXT NOT NULL DEFAULT 'info', refs TEXT NOT NULL DEFAULT '{}', untrusted INTEGER NOT NULL DEFAULT 1,
    tainted INTEGER NOT NULL DEFAULT 1, status TEXT NOT NULL DEFAULT 'pending', reason TEXT NOT NULL DEFAULT '',
    created REAL NOT NULL, decided REAL, message_id INTEGER
);
CREATE INDEX IF NOT EXISTS ix_handoffs_status ON handoffs(status);
-- Habit learning: signals from the user's own words/actions, and habits (proposed -> active | rejected | deleted).
CREATE TABLE IF NOT EXISTS signals (
    id INTEGER PRIMARY KEY, ts REAL NOT NULL, kind TEXT NOT NULL, subject TEXT NOT NULL DEFAULT '',
    value TEXT NOT NULL DEFAULT '', ref TEXT NOT NULL DEFAULT '', untrusted INTEGER NOT NULL DEFAULT 0, thread_id INTEGER
);
CREATE INDEX IF NOT EXISTS ix_signals_ts ON signals(ts);
-- Plan-and-Execute: the plan a long request was worked through (wisp/planning.py).
CREATE TABLE IF NOT EXISTS run_plans (
    run_id TEXT PRIMARY KEY, thread_id INTEGER, request TEXT NOT NULL DEFAULT '', steps TEXT NOT NULL DEFAULT '[]',
    replans INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL, updated REAL NOT NULL
);
-- Reflexion-style lessons from the assistant's own attempts (wisp/experience.py). status: candidate | active |
-- retired. cause: the kind of failure it came from (wisp/failures.py). retired_from: the status it can go back to.
CREATE TABLE IF NOT EXISTS experiences (
    id INTEGER PRIMARY KEY, created REAL NOT NULL, updated REAL NOT NULL, last_used REAL, text TEXT NOT NULL,
    trigger TEXT NOT NULL DEFAULT '', source TEXT NOT NULL DEFAULT '', outcome TEXT NOT NULL DEFAULT '',
    uses INTEGER NOT NULL DEFAULT 0, helpful INTEGER NOT NULL DEFAULT 0, harmful INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'active', untrusted INTEGER NOT NULL DEFAULT 0, tainted INTEGER NOT NULL DEFAULT 0,
    retired_reason TEXT NOT NULL DEFAULT '', cause TEXT NOT NULL DEFAULT '', superseded_by INTEGER,
    retired_from TEXT NOT NULL DEFAULT '', asked TEXT NOT NULL DEFAULT ''
);
-- Which lessons were in front of which answer, and what that said about them: a later correction finds them here.
-- result: shown | checked | unchecked | repaired | failed | outside | asked | corrected | lookback. credit: 1, 0, -1.
CREATE TABLE IF NOT EXISTS experience_uses (
    id INTEGER PRIMARY KEY, experience_id INTEGER NOT NULL, run_id TEXT NOT NULL, thread_id INTEGER, message_id INTEGER,
    ts REAL NOT NULL, result TEXT NOT NULL DEFAULT 'shown', causes TEXT NOT NULL DEFAULT '',
    credit INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_experience_uses_run ON experience_uses(run_id);
CREATE INDEX IF NOT EXISTS ix_experience_uses_message ON experience_uses(message_id);
-- Long-term memory (wisp/memory). Every row carries its namespace (ns): one user of one agent today, a tenant's
-- user later. Only wisp/memory/store.py reads or writes these tables (tests/test_architecture.py checks).
-- status: active | candidate (waiting for the user's OK) | superseded | archived | deleted (content erased).
-- trust: user_said | user_confirmed | inferred | outside | legacy. source_msgs: JSON list of message ids.
CREATE TABLE IF NOT EXISTS memories (
    id INTEGER PRIMARY KEY, ns TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'fact', content TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active', trust TEXT NOT NULL, confidence REAL NOT NULL DEFAULT 1.0,
    source_thread INTEGER, source_msgs TEXT NOT NULL DEFAULT '[]', supersedes INTEGER, reason TEXT NOT NULL DEFAULT '',
    forget_terms TEXT NOT NULL DEFAULT '', created REAL NOT NULL, updated REAL NOT NULL, last_used REAL,
    use_count INTEGER NOT NULL DEFAULT 0, search_keys TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ix_memories_ns ON memories(ns, status);
CREATE TABLE IF NOT EXISTS memory_events (
    id INTEGER PRIMARY KEY, ns TEXT NOT NULL, memory_id INTEGER, action TEXT NOT NULL, run_id TEXT,
    detail TEXT NOT NULL DEFAULT '{}', ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_memory_events_ns ON memory_events(ns, ts);
CREATE TABLE IF NOT EXISTS memory_meta (ns TEXT NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL, PRIMARY KEY (ns, key));
CREATE TABLE IF NOT EXISTS habits (
    id INTEGER PRIMARY KEY, text TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'other', evidence TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'proposed', created REAL NOT NULL, decided REAL
);
-- To-dos shown on the desktop board. source: user | agent; untrusted: the agent wrote it after outside content.
CREATE TABLE IF NOT EXISTS todos (
    id INTEGER PRIMARY KEY, text TEXT NOT NULL, due TEXT NOT NULL DEFAULT '', done INTEGER NOT NULL DEFAULT 0,
    source TEXT NOT NULL DEFAULT 'user', untrusted INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL, done_at REAL
);
-- Reminders (wisp/reminders.py): pushed as written at `due`; untrusted: set after outside content was read.
-- repeat: weekday digits (Mon=0) for a repeating reminder, '' for one-time; times: 'HH:MM,HH:MM' when repeating.
CREATE TABLE IF NOT EXISTS reminders (
    id INTEGER PRIMARY KEY, text TEXT NOT NULL, due REAL NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
    created REAL NOT NULL, sent REAL, untrusted INTEGER NOT NULL DEFAULT 0, thread_id INTEGER,
    repeat TEXT NOT NULL DEFAULT '', times TEXT NOT NULL DEFAULT ''
);
-- China's public holidays (off=1) and make-up workdays (off=0), per year, for workday / trading-day repeats
-- (wisp/holidays.py). holiday_years: ok=0 records a failed attempt, retried later.
CREATE TABLE IF NOT EXISTS holidays (date TEXT PRIMARY KEY, off INTEGER NOT NULL, name TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS holiday_years (year INTEGER PRIMARY KEY, fetched REAL NOT NULL, ok INTEGER NOT NULL);
-- MCP servers the user added (wisp/mcp_hub.py): a command run on this computer. env values 'secret:NAME' are read
-- from secure storage when the server starts. Tools: mode ask (default, needs the user's OK) | read (the user
-- marked it read-only) | off; hint_read is the server's own claim, shown but never trusted.
CREATE TABLE IF NOT EXISTS mcp_servers (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, command TEXT NOT NULL, args TEXT NOT NULL DEFAULT '[]',
    env TEXT NOT NULL DEFAULT '{}', cwd TEXT NOT NULL DEFAULT '', description TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1, error TEXT NOT NULL DEFAULT '', refreshed REAL, created REAL NOT NULL
);
-- Skills (wisp/skills.py): instructions for kinds of tasks, installed by the user; files copied in.
CREATE TABLE IF NOT EXISTS skills (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, description TEXT NOT NULL, source TEXT NOT NULL DEFAULT '',
    size INTEGER NOT NULL DEFAULT 0, enabled INTEGER NOT NULL DEFAULT 1, created REAL NOT NULL, updated REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS skill_files (
    id INTEGER PRIMARY KEY, skill_id INTEGER NOT NULL, path TEXT NOT NULL, content TEXT NOT NULL,
    UNIQUE(skill_id, path)
);
CREATE TABLE IF NOT EXISTS mcp_calls (
    id INTEGER PRIMARY KEY, server_id INTEGER NOT NULL, tool TEXT NOT NULL, ms INTEGER NOT NULL,
    outcome TEXT NOT NULL, created REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_mcp_calls_created ON mcp_calls(created);
CREATE TABLE IF NOT EXISTS spans (
    id INTEGER PRIMARY KEY, run_id TEXT NOT NULL, thread_id INTEGER, task_id INTEGER, goal_id INTEGER,
    step INTEGER NOT NULL DEFAULT 0, kind TEXT NOT NULL, name TEXT NOT NULL, started REAL NOT NULL,
    ms INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'ok', sig TEXT NOT NULL DEFAULT '',
    input TEXT NOT NULL DEFAULT '', output TEXT NOT NULL DEFAULT '', prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0, cached_tokens INTEGER NOT NULL DEFAULT 0,
    detail TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS ix_spans_run ON spans(run_id);
CREATE INDEX IF NOT EXISTS ix_spans_started ON spans(started);
CREATE TABLE IF NOT EXISTS mcp_tools (
    id INTEGER PRIMARY KEY, server_id INTEGER NOT NULL, name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
    schema TEXT NOT NULL DEFAULT '{}', hint_read INTEGER NOT NULL DEFAULT 0, mode TEXT NOT NULL DEFAULT 'ask',
    UNIQUE(server_id, name)
);
-- Workflows (LangGraph engine, wisp/workflows.py): one row per workflow, one per node, and the side effects done
-- inside nodes (idempotency: a retried node never repeats a write, purchase or computer action).
CREATE TABLE IF NOT EXISTS workflows (
    id INTEGER PRIMARY KEY, title TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'running', thread_id INTEGER,
    created REAL NOT NULL, finished REAL, budget_tokens INTEGER NOT NULL DEFAULT 200000,
    tokens_used INTEGER NOT NULL DEFAULT 0, error TEXT NOT NULL DEFAULT '', review INTEGER NOT NULL DEFAULT 0,
    untrusted INTEGER NOT NULL DEFAULT 0, tainted INTEGER NOT NULL DEFAULT 0,
    request TEXT NOT NULL DEFAULT '', final_result TEXT NOT NULL DEFAULT '', review_tokens INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS wf_nodes (
    id INTEGER PRIMARY KEY, workflow_id INTEGER NOT NULL, node_id TEXT NOT NULL, task TEXT NOT NULL,
    depends_on TEXT NOT NULL DEFAULT '[]', resources TEXT NOT NULL DEFAULT '[]', status TEXT NOT NULL DEFAULT 'pending',
    told_time TEXT NOT NULL DEFAULT '', -- the "Now: ..." line the step was given
    result TEXT NOT NULL DEFAULT '', untrusted INTEGER NOT NULL DEFAULT 0, tainted INTEGER NOT NULL DEFAULT 0,
    tokens INTEGER NOT NULL DEFAULT 0, started REAL, finished REAL, heartbeat REAL, error TEXT NOT NULL DEFAULT '',
    run_id TEXT NOT NULL DEFAULT '', UNIQUE(workflow_id, node_id)
);
CREATE TABLE IF NOT EXISTS side_effects (
    id INTEGER PRIMARY KEY, key TEXT NOT NULL UNIQUE, workflow_id INTEGER NOT NULL, node_id TEXT NOT NULL,
    tool TEXT NOT NULL, result TEXT NOT NULL, ts REAL NOT NULL, status TEXT NOT NULL DEFAULT 'done'
);
CREATE TABLE IF NOT EXISTS accessible_folders (
    id TEXT PRIMARY KEY, path TEXT NOT NULL UNIQUE, identity TEXT NOT NULL, created REAL NOT NULL
);
-- Job search (wisp/career.py): postings the agent keeps for the user's own search, deduped on company+title+city.
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY, dedupe_key TEXT NOT NULL UNIQUE, company TEXT NOT NULL, title TEXT NOT NULL,
    city TEXT NOT NULL DEFAULT '', url TEXT NOT NULL DEFAULT '', other_urls TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT '', jd TEXT NOT NULL DEFAULT '', jd_hash TEXT NOT NULL DEFAULT '',
    fit TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'new', reason TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT '', untrusted INTEGER NOT NULL DEFAULT 1, pushed_at REAL, first_seen REAL NOT NULL,
    last_checked REAL, changed_at REAL, closed_at REAL, updated REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS job_events (
    id INTEGER PRIMARY KEY, job_id INTEGER NOT NULL, kind TEXT NOT NULL, text TEXT NOT NULL DEFAULT '',
    run_id TEXT NOT NULL DEFAULT '', ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_job_events_job ON job_events(job_id);
-- The user's own servers (wisp/servers.py): only the user adds them; checks run without a model.
CREATE TABLE IF NOT EXISTS servers (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, url TEXT NOT NULL DEFAULT '', ssh TEXT NOT NULL DEFAULT '',
    ssh_key TEXT NOT NULL DEFAULT '', services TEXT NOT NULL DEFAULT '', interval_minutes INTEGER NOT NULL DEFAULT 5,
    enabled INTEGER NOT NULL DEFAULT 1, state TEXT NOT NULL DEFAULT 'unknown', state_since REAL,
    fails INTEGER NOT NULL DEFAULT 0, last_check REAL, next_check REAL, created REAL NOT NULL,
    security INTEGER NOT NULL DEFAULT 0, baseline TEXT NOT NULL DEFAULT '', alerts TEXT NOT NULL DEFAULT '',
    snapshot TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS server_checks (
    id INTEGER PRIMARY KEY, server_id INTEGER NOT NULL, ts REAL NOT NULL, state TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '', detail TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ix_server_checks ON server_checks(server_id, ts);
-- Read-only Chrome: only the user adds sites. Counts include failed loads and manual login windows.
CREATE TABLE IF NOT EXISTS browser_sites (
    id INTEGER PRIMARY KEY, domain TEXT NOT NULL UNIQUE, daily_pages INTEGER NOT NULL DEFAULT 60
        CHECK(daily_pages BETWEEN 1 AND 10000),
    state TEXT NOT NULL DEFAULT 'ok' CHECK(state IN ('ok', 'needs_user', 'paused')),
    state_reason TEXT NOT NULL DEFAULT '', pages_today INTEGER NOT NULL DEFAULT 0,
    day TEXT NOT NULL DEFAULT '', last_load REAL, created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS browser_loads (
    id INTEGER PRIMARY KEY, site_id INTEGER NOT NULL, ts REAL NOT NULL, url TEXT NOT NULL,
    outcome TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_browser_loads ON browser_loads(site_id, ts);
CREATE TABLE IF NOT EXISTS browser_waits (
    id INTEGER PRIMARY KEY, domain TEXT NOT NULL, owner_kind TEXT NOT NULL, owner_id INTEGER NOT NULL,
    created REAL NOT NULL, url TEXT NOT NULL, UNIQUE(domain, owner_kind, owner_id)
);
"""

JSON_COLUMNS = {"meta", "detail", "params", "options", "refs", "depends_on", "resources"}


def _decode(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    d = dict(row)
    for k in JSON_COLUMNS & d.keys():
        try:
            d[k] = json.loads(d[k])
        except (TypeError, ValueError):
            pass
    return d


class DB:
    """Thread-safe thin wrapper. All writes are tiny, so one lock is plenty."""

    def __init__(self, path: Path | str, clock: Clock | None = None):
        self.clock = clock or RealClock()
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._lock = threading.RLock()
        with self._lock:
            self._conn.executescript(SCHEMA)
            for ddl in ("ALTER TABLE threads ADD COLUMN tainted INTEGER NOT NULL DEFAULT 0",
                        # memory recall, second channel: words the model gave for finding a memory (never shown)
                        "ALTER TABLE memories ADD COLUMN search_keys TEXT NOT NULL DEFAULT ''",
                        "ALTER TABLE workflows ADD COLUMN request TEXT NOT NULL DEFAULT ''",
                        "ALTER TABLE workflows ADD COLUMN final_result TEXT NOT NULL DEFAULT ''",
                        "ALTER TABLE workflows ADD COLUMN review_tokens INTEGER NOT NULL DEFAULT 0",
                        "ALTER TABLE wf_nodes ADD COLUMN told_time TEXT NOT NULL DEFAULT ''",
                        "ALTER TABLE side_effects ADD COLUMN status TEXT NOT NULL DEFAULT 'done'",
                        "ALTER TABLE threads ADD COLUMN untrusted INTEGER NOT NULL DEFAULT 0",
                        "ALTER TABLE approvals ADD COLUMN reason TEXT NOT NULL DEFAULT ''",
                        "ALTER TABLE threads ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0",
                        "ALTER TABLE profile ADD COLUMN language TEXT NOT NULL DEFAULT 'en'",
                        "ALTER TABLE feed ADD COLUMN link TEXT NOT NULL DEFAULT ''",
                        "ALTER TABLE threads ADD COLUMN space_id INTEGER",
                        "ALTER TABLE profile ADD COLUMN feed_prompt TEXT NOT NULL DEFAULT "
                        "'A short, skimmable feed about my goals, inbox and background tasks. No clickbait.'",
                        # Goal Runner state (P1). autopilot is opt-in so existing goals never start running.
                        "ALTER TABLE goals ADD COLUMN autopilot INTEGER NOT NULL DEFAULT 0",
                        "ALTER TABLE goals ADD COLUMN run_state TEXT NOT NULL DEFAULT 'active'",
                        "ALTER TABLE goals ADD COLUMN next_action TEXT NOT NULL DEFAULT ''",
                        "ALTER TABLE goals ADD COLUMN blockers TEXT NOT NULL DEFAULT ''",
                        "ALTER TABLE goals ADD COLUMN state_untrusted INTEGER NOT NULL DEFAULT 0",
                        "ALTER TABLE goals ADD COLUMN next_wake_at REAL",
                        "ALTER TABLE goals ADD COLUMN budget_wakes INTEGER NOT NULL DEFAULT 30",
                        "ALTER TABLE goals ADD COLUMN wakes_used INTEGER NOT NULL DEFAULT 0",
                        "ALTER TABLE goals ADD COLUMN budget_tokens INTEGER NOT NULL DEFAULT 0",
                        "ALTER TABLE goals ADD COLUMN tokens_used INTEGER NOT NULL DEFAULT 0",
                        "ALTER TABLE goals ADD COLUMN idle_streak INTEGER NOT NULL DEFAULT 0",
                        "ALTER TABLE goals ADD COLUMN thread_id INTEGER",
                        "ALTER TABLE task_runs ADD COLUMN untrusted INTEGER NOT NULL DEFAULT -1",
                        "ALTER TABLE task_runs ADD COLUMN tainted INTEGER NOT NULL DEFAULT -1",
                        "ALTER TABLE approvals ADD COLUMN goal_id INTEGER",
                        "ALTER TABLE grants ADD COLUMN goal_id INTEGER",
                        # P2: was this message written after outside content was read? -1 = unknown (older rows)
                        "ALTER TABLE messages ADD COLUMN untrusted INTEGER NOT NULL DEFAULT -1",
                        "ALTER TABLE servers ADD COLUMN security INTEGER NOT NULL DEFAULT 0",
                        "ALTER TABLE servers ADD COLUMN baseline TEXT NOT NULL DEFAULT ''",
                        "ALTER TABLE servers ADD COLUMN alerts TEXT NOT NULL DEFAULT ''",
                        "ALTER TABLE servers ADD COLUMN snapshot TEXT NOT NULL DEFAULT ''",
                        # P3: why the next run happens early (an event), built by Wisp itself: trusted text.
                        "ALTER TABLE goals ADD COLUMN wake_reason TEXT NOT NULL DEFAULT ''",
                        "ALTER TABLE tasks ADD COLUMN wake_reason TEXT NOT NULL DEFAULT ''",
                        # An ongoing goal (a watch: "keep an eye on chip stocks") never completes; its budget is
                        # per rolling 7 days instead of for its whole life.
                        "ALTER TABLE goals ADD COLUMN ongoing INTEGER NOT NULL DEFAULT 0",
                        # Real mailbox binding: where a message came from (demo seed / imap account).
                        "ALTER TABLE mail ADD COLUMN source TEXT NOT NULL DEFAULT 'demo'",
                        "ALTER TABLE mail ADD COLUMN account TEXT NOT NULL DEFAULT ''",
                        "ALTER TABLE mail ADD COLUMN uid INTEGER",
                        "ALTER TABLE mail ADD COLUMN message_id TEXT NOT NULL DEFAULT ''",
                        "CREATE INDEX IF NOT EXISTS ix_mail_account_uid ON mail(account, uid)",
                        "ALTER TABLE profile ADD COLUMN avatar_id INTEGER",
                        "ALTER TABLE profile ADD COLUMN proactive TEXT NOT NULL DEFAULT '{}'",
                        # 0 once the user cleared the sample mail/events: never seed them again.
                        "ALTER TABLE profile ADD COLUMN demo_data INTEGER NOT NULL DEFAULT 1",
                        # the background task / goal that asked (shown on the approval card)
                        "ALTER TABLE approvals ADD COLUMN source TEXT NOT NULL DEFAULT ''",
                        # the user's time zone (IANA name); '' = the computer's own
                        "ALTER TABLE profile ADD COLUMN timezone TEXT NOT NULL DEFAULT ''",
                        "ALTER TABLE reminders ADD COLUMN repeat TEXT NOT NULL DEFAULT ''",
                        "ALTER TABLE reminders ADD COLUMN times TEXT NOT NULL DEFAULT ''",
                        # fixed-time tasks (wisp/repeat.py): when set, they replace interval_minutes
                        "ALTER TABLE tasks ADD COLUMN repeat TEXT NOT NULL DEFAULT ''",
                        "ALTER TABLE tasks ADD COLUMN times TEXT NOT NULL DEFAULT ''",
                        # prompt tokens the model endpoint served from its prefix cache (part of prompt_tokens)
                        "ALTER TABLE brain_usage ADD COLUMN cached_tokens INTEGER NOT NULL DEFAULT 0",
                        # A task that asks in the main conversation before it runs (the user may be away or
                        # busy, e.g. job picks that need their Edge), and when it last asked.
                        "ALTER TABLE tasks ADD COLUMN ask_first INTEGER NOT NULL DEFAULT 0",
                        "ALTER TABLE tasks ADD COLUMN asked_at REAL NOT NULL DEFAULT 0",
                        "ALTER TABLE experiences ADD COLUMN cause TEXT NOT NULL DEFAULT ''",
                        "ALTER TABLE experiences ADD COLUMN retired_from TEXT NOT NULL DEFAULT ''",
                        # the request a lesson came from: what a new request is compared with (lesson_match.py)
                        "ALTER TABLE experiences ADD COLUMN asked TEXT NOT NULL DEFAULT ''"):
                try:  # upgrade databases created by older versions
                    self._conn.execute(ddl)
                except sqlite3.OperationalError:
                    pass
            try:  # look-back: the last user message already looked back over. Runs once, when the column is added:
                self._conn.execute("ALTER TABLE threads ADD COLUMN lookback_msg INTEGER NOT NULL DEFAULT 0")
                # chats from before the upgrade count as looked back, so it doesn't spend tokens on old history.
                self._conn.execute("UPDATE threads SET lookback_msg = (SELECT COALESCE(MAX(id), 0) FROM messages "
                                   "WHERE messages.thread_id = threads.id)")
            except sqlite3.OperationalError:
                pass
            try:  # lessons: which one replaced which. Older rows only say so in words ("superseded by #7").
                self._conn.execute("ALTER TABLE experiences ADD COLUMN superseded_by INTEGER")
                self._conn.execute("UPDATE experiences SET superseded_by=CAST(substr(retired_reason, 16) AS INTEGER), "
                                   "retired_from='active' WHERE retired_reason LIKE 'superseded by #%'")
            except sqlite3.OperationalError:
                pass
            try:  # calendar.source: 'demo' for the seeded sample events. Runs once, when the column is added:
                self._conn.execute("ALTER TABLE calendar ADD COLUMN source TEXT NOT NULL DEFAULT 'user'")
                # older databases: only rows that exactly match the original sample events count as demo.
                self._conn.execute(
                    "UPDATE calendar SET source='demo' WHERE (title='Weekly planning' AND location='') "
                    "OR (title='Dentist cleaning' AND location='Bright Smile Dental') "
                    "OR (title='Lunch with Sam' AND location='Cafe Lune') OR (title='Group long run' AND location='Boathouse')")
            except sqlite3.OperationalError:
                pass
            self._conn.execute("INSERT OR IGNORE INTO profile (id) VALUES (1)")
            if not self.one("SELECT id FROM threads WHERE kind='main'"):
                self.insert("threads", title="Main", kind="main", created=self.clock.now())
            self.apply_timezone()

    def apply_timezone(self) -> None:
        """Use the user's time zone (Settings) for every 'today' / 'now' instead of the computer's."""
        from .clock import resolve_tz
        try:
            self.clock.tz = resolve_tz(self.profile().get("timezone", ""))
        except ValueError:
            self.clock.tz = None

    # -- primitives ---------------------------------------------------------
    def execute(self, sql: str, params: tuple | list = ()) -> sqlite3.Cursor:
        with self._lock:
            return self._conn.execute(sql, params)

    def all(self, sql: str, params: tuple | list = ()) -> list[dict[str, Any]]:
        with self._lock:
            return [_decode(r) for r in self._conn.execute(sql, params).fetchall()]

    def one(self, sql: str, params: tuple | list = ()) -> dict[str, Any] | None:
        with self._lock:
            return _decode(self._conn.execute(sql, params).fetchone())

    def insert(self, table: str, **values: Any) -> int:
        values = {k: (json.dumps(v) if k in JSON_COLUMNS and not isinstance(v, str) else v) for k, v in values.items()}
        cols = ", ".join(values)
        marks = ", ".join("?" for _ in values)
        with self._lock:
            cur = self._conn.execute(f"INSERT INTO {table} ({cols}) VALUES ({marks})", list(values.values()))
            return int(cur.lastrowid)

    def update(self, table: str, row_id: Any, key: str = "id", **values: Any) -> None:
        if not values:
            return
        values = {k: (json.dumps(v) if k in JSON_COLUMNS and not isinstance(v, str) else v) for k, v in values.items()}
        sets = ", ".join(f"{k} = ?" for k in values)
        with self._lock:
            self._conn.execute(f"UPDATE {table} SET {sets} WHERE {key} = ?", [*values.values(), row_id])

    def get(self, table: str, row_id: Any, key: str = "id") -> dict[str, Any] | None:
        return self.one(f"SELECT * FROM {table} WHERE {key} = ?", (row_id,))

    # -- conveniences ---------------------------------------------------------
    @property
    def main_thread_id(self) -> int:
        return self.one("SELECT id FROM threads WHERE kind='main'")["id"]

    def profile(self) -> dict[str, Any]:
        return self.get("profile", 1)

    def log(self, kind: str, summary: str, run_id: str | None = None, **detail: Any) -> int:
        return self.insert("activity", ts=self.clock.now(), run_id=run_id, kind=kind, summary=summary, detail=detail)
