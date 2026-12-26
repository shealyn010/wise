"""Tools the agent can call. Each tool declares the Sentinel Action it needs (if any)."""
from __future__ import annotations

import asyncio
import json
import re
import time
from datetime import datetime
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import urlparse

from . import connectors as C
from . import browser, career, handoff, servers
from .clip import clip
from .db import DB
from .events import EventBus
from . import avatar as AV
from . import computer
from . import vision
from . import weather
from . import finance
from . import technews
from .guard import filter_sensitive_email, wrap_untrusted
from .sentinel import SURROGATE_RE, Action, Sentinel

MEMORY_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,40}\.md$")


@dataclass
class RunContext:
    db: DB
    bus: EventBus
    sentinel: Sentinel
    workspace: Path
    run_id: str
    thread_id: int | None  # None for background task runs
    task_id: int | None = None
    tainted: bool = False  # has read private data (persists per thread)
    untrusted_seen: bool = False  # has ingested outside content (mail, web) during this run
    # Read content the user didn't write (files, images, calendar invites): not wrapped as untrusted, but a memory
    # proposed after it is judged as possibly coming from outside (wisp/memory/gate.py).
    outside_read: bool = False
    memory_searches: int = 0  # memory_search calls in this run (capped: MEMORY_SEARCHES)
    post: Callable[..., Any] | None = None  # agent.post_message bound to this run
    deliver: Callable[[int], Any] | None = None  # agent.deliverer.process: check and send a hand-off (goal_notify)
    asked_user: bool = False
    has_new_message: Callable[[], bool] | None = None  # set by interactive runs
    notes: list[str] = field(default_factory=list)
    refs: list[str] = field(default_factory=list)  # facts this run relied on ('mail:5', 'event:2'): hand-off checks
    # Goal Runner (P1): set when this background run is advancing one goal.
    goal_id: int | None = None
    progress: bool = False  # logged progress or finished a step this run
    wake_scheduled: bool = False
    final_state: str | None = None  # done | blocked | waiting_user, when the run ended the goal's active phase
    questions: list[str] = field(default_factory=list)  # goal_need_user questions, posted after the run
    tokens: int = 0
    steps: int = 0
    # Model tiers (P4): why the next step goes to the planner, and calls already made (loop detection).
    escalate: str | None = None
    call_sigs: set = field(default_factory=set)
    # In-run compaction: originals of tool results cleared from the prompt, by tool_call_id (the reviewer sees them).
    cleared: dict = field(default_factory=dict)
    cap_escalated: bool = False
    force_planner: bool = False  # the user asked for the stronger model for this request ("/pro ...")
    plan: Any = None  # Plan-and-Execute: wisp.planning.Plan for a long request
    plan_tried: bool = False  # the planner was already asked for this request
    # Middleware state, reset per request (wisp/middleware): deferred tools loaded with tool_search, and loop
    # detection's (result digest, repeats) by call signature.
    promoted: set = field(default_factory=set)
    loop: dict = field(default_factory=dict)
    loop_note: str = ""
    loop_stop: bool = False
    lessons: list = field(default_factory=list)  # experience ids shown to this run (judged when it ends)
    problems: list = field(default_factory=list)  # what went wrong, as failures.Problem (review, step limit, plan)
    reviews: list = field(default_factory=list)  # each result review: True accepted, False rejected, None no verdict
    tool_failures: dict = field(default_factory=dict)  # tool name -> its last failure, until a later call works
    # Computer control: the latest numbered element list (computer_look / computer_act) and actions taken this run.
    screen_items: list | None = None
    screen_window: str = ""
    # The window that list belongs to (handle + process id): every step is sent there and nowhere else.
    screen_hwnd: int = 0
    screen_pid: int = 0
    screen_seen: float = 0.0  # when it was listed (_clock); steps on an old look are refused
    screen_process: str = ''
    foreground_window: dict = field(default_factory=dict)
    computer_actions: int = 0
    # Workflows: (workflow id, node id) when this run is one node of a workflow; who is asking (approval cards);
    # a check called before every tool call that says why the run must stop (cancelled, over budget), if it must.
    workflow: tuple | None = None
    source: str = ""
    stop_check: Callable[[], str | None] | None = None
    # Look-back and check-in copies run on Wise's own initiative: an action that would need the user's OK is
    # refused instead of queued, so they never fill the approval list (they hand over a decision instead).
    no_asks: bool = False
    effect_counts: dict[str, int] = field(default_factory=dict)
    workflow_accounted_tokens: int = 0
    request: str = ''
    told_time: str = ''  # the "Now: ..." line this request's model was given: its answer is reviewed against the same
    call_tool: Callable[[str, dict], Awaitable[str]] | None = None  # guarded nested requests, bound by Agent

    def new_request(self) -> None:
        """A chat run moved on to a new request: per-request state starts over (follow-ups folded into an
        unanswered request keep it)."""
        self.plan, self.plan_tried, self.problems, self.lessons = None, False, [], []
        self.reviews, self.tool_failures = [], {}
        self.promoted, self.loop, self.loop_note, self.loop_stop = set(), {}, "", False

    @property
    def files_dir(self) -> Path:
        return self.workspace / "files"

    @property
    def memory_dir(self) -> Path:
        return self.workspace / "memory"


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict[str, Any]
    handler: Callable[[RunContext, dict], Awaitable[str]]
    action: Callable[[RunContext, dict], Action | None] | None = None
    reads_user_data: bool = False
    untrusted: bool = False  # output comes from outside and must be labelled
    validate: Callable[[dict], str | None] | None = None  # argument check run before asking Sentinel
    check: Callable[[RunContext, dict], str | None] | None = None  # like validate, but sees the run (before Sentinel)
    write_path: Callable[[RunContext, dict], Path] | None = None

    def schema(self) -> dict:
        return {"type": "function", "function": {"name": self.name, "description": self.description,
                                                 "parameters": self.parameters}}


def _obj(props: dict, required: list[str] | None = None) -> dict:
    return {"type": "object", "properties": props, "required": required or []}


S = {"type": "string"}
I = {"type": "integer"}


def _safe_file(ctx: RunContext, rel: str) -> Path:
    base = ctx.files_dir.resolve()
    p = (base / rel).resolve()
    if base != p and base not in p.parents:
        raise ValueError("path escapes the workspace")
    return p


def _act(connector: str, method: str, cls: str, target: Callable[[dict], str] | str = "",
         purpose: Callable[[dict], str] | str = "") -> Callable[[RunContext, dict], Action]:
    def build(ctx: RunContext, a: dict) -> Action:
        return Action(connector, method, cls,
                      target=target(a) if callable(target) else target,
                      purpose=purpose(a) if callable(purpose) else purpose,
                      params=a, tainted=ctx.tainted, run_id=ctx.run_id, task_id=ctx.task_id,
                      untrusted_seen=ctx.untrusted_seen, goal_id=ctx.goal_id, source=ctx.source)
    return build


def _goal_act(method: str, purpose: Callable[[dict], str],
              target: Callable[[RunContext, dict], str] | None = None) -> Callable[[RunContext, dict], Action]:
    """Actions on goal state. By default the target is the goal this run is advancing."""
    def build(ctx: RunContext, a: dict) -> Action:
        return Action("self", method, "write", target=target(ctx, a) if target else f"goal:{ctx.goal_id}",
                      purpose=purpose(a), params=a, tainted=ctx.tainted, run_id=ctx.run_id, task_id=ctx.task_id,
                      untrusted_seen=ctx.untrusted_seen, goal_id=ctx.goal_id)
    return build


EMAIL_ADDR = re.compile(r"^[\w.+-]+@[\w-]+(\.[\w-]+)+$")


def _need_email(a: dict) -> str | None:
    return None if EMAIL_ADDR.match(str(a.get("to", "")).strip()) else "a valid recipient email address is required"


def _need_iso(a: dict) -> str | None:
    try:
        datetime.fromisoformat(str(a.get("start", "")))
        if a.get("end"):
            datetime.fromisoformat(str(a["end"]))
    except ValueError:
        return "start/end must be ISO dates like 2026-11-20T15:00"
    return None


def _need_item(a: dict) -> str | None:
    if not C.shop_item(str(a.get("item_id", ""))):
        return f"unknown item_id {a.get('item_id')!r}; use shop_search first"
    try:
        q = int(a.get("qty", 1))
    except (TypeError, ValueError):
        return "qty must be a whole number"
    return None if 1 <= q <= 20 else "qty must be between 1 and 20"


def _need_memory_name(a: dict) -> str | None:
    if not MEMORY_NAME.match(str(a.get("file", "user.md"))):
        return "invalid memory file name (use e.g. notes.md)"
    if a.get("file", "user.md") == "user.md" and a.get("mode") == "replace":
        # One approved rewrite used to erase every memory left out of it (a real model wiped 400+ that way).
        return ("user.md can't be rewritten whole: add one fact per call, with replaces=[ids] when it updates "
                "a memory; use memory_forget to delete")
    return None


def _need_safe_url(a: dict) -> str | None:
    url = str(a.get("url", ""))
    if SURROGATE_RE.search(urlparse(url).netloc):
        return "credentials may only go in the path, query, headers or body — not the host or port"
    return None


def _need_minutes(a: dict) -> str | None:
    if str(a.get("at") or "").strip():
        return None  # fixed clock times instead of an interval
    try:
        return None if 1 <= int(a.get("every_minutes")) <= 525600 else "every_minutes must be 1..525600"
    except (TypeError, ValueError):
        return "every_minutes must be a whole number"


# -- handlers -------------------------------------------------------------------------
def _files_check(operation):
    def check(ctx, a):
        if operation == 'list' and not a.get('folder'):
            return None
        if not isinstance(a.get('folder'), str):
            return 'Choose an accessible folder first (files_list without arguments lists them)'
        if operation == 'read' and (not isinstance(a.get('path'), str) or not a['path']):
            return 'Use a relative file path'
        try:
            ctx.db.file_access.resolve(a['folder'], a.get('path', '.'))
            if operation == 'search' and (not isinstance(a.get('query'), str) or not a['query'].strip()
                                          or len(a['query']) > 200):
                return 'Search needs 1 to 200 characters'
        except (OSError, ValueError) as e:
            return str(e)
        return None
    return check


def _files_action(operation):
    def build(ctx, a):
        folder = ctx.db.get('accessible_folders', a.get('folder')) if a.get('folder') else None
        return Action('files', 'read' if folder else 'folders', 'read',
                      target=f"folder:{folder['id']}" if folder else 'catalog',
                      purpose=(f"Read from folder “{folder['path']}”: {operation} {a.get('path', '.')}" if folder
                               else 'List the folders you made accessible'), params=a, tainted=ctx.tainted,
                      run_id=ctx.run_id, task_id=ctx.task_id, goal_id=ctx.goal_id,
                      untrusted_seen=ctx.untrusted_seen, source=ctx.source)
    return build


async def h_files_list(ctx, a):
    access = ctx.db.file_access
    return json.dumps(access.listing(a['folder'], a.get('path', '.')) if a.get('folder') else access.folders(),
                      ensure_ascii=False)


async def h_files_read(ctx, a):
    # Successful file data can itself begin with ERROR:/DENIED:. Keep it distinguishable from handler
    # failures so the common execution layer always applies untrusted marking and injection detection.
    return f"[file:{a['path']}]\n" + ctx.db.file_access.read(a['folder'], a['path'])


async def h_files_search(ctx, a):
    return json.dumps(ctx.db.file_access.search(a['folder'], a['query'], a.get('path', '.')), ensure_ascii=False)


def _doc_folder(ctx, a):
    """The folder a doc_search/doc_read call reads from (None when the document isn't open)."""
    row = ctx.db.longdocs.doc_row(a.get('doc')) if isinstance(a.get('doc'), int) else None
    return row['folder'] if row else None


def _doc_check(operation):
    def check(ctx, a):
        if operation == 'open':
            return _files_check('read')(ctx, a)
        if not isinstance(a.get('doc'), int) or not _doc_folder(ctx, a):
            return 'No such open document; open it with doc_open first (doc is the number it returned)'
        if operation == 'search' and (not isinstance(a.get('query'), str) or not a['query'].strip()
                                      or len(a['query']) > 300):
            return 'Search needs 1 to 300 characters'
        for key in ('start', 'chars', 'limit'):
            if key in a and a[key] is not None and not isinstance(a[key], int):
                return f'{key} must be a whole number'
        return None
    return check


def _doc_action(operation):
    def build(ctx, a):
        fid = a.get('folder') if operation == 'open' else _doc_folder(ctx, a)
        folder = ctx.db.get('accessible_folders', fid) if fid else None
        what = a.get('path') if operation == 'open' else f"document {a.get('doc')}"
        return Action('files', 'read', 'read', target=f"folder:{folder['id'] if folder else '?'}",
                      purpose=f"Read from folder “{folder['path'] if folder else '?'}”: {operation} {what}",
                      params=a, tainted=ctx.tainted, run_id=ctx.run_id, task_id=ctx.task_id, goal_id=ctx.goal_id,
                      untrusted_seen=ctx.untrusted_seen, source=ctx.source)
    return build


async def h_doc_open(ctx, a):
    summary = await asyncio.to_thread(ctx.db.longdocs.open, a['folder'], a['path'])
    return json.dumps(summary, ensure_ascii=False)


async def h_doc_search(ctx, a):
    return json.dumps(ctx.db.longdocs.search(a['doc'], a['query'], a.get('limit') or 6), ensure_ascii=False)


async def h_doc_read(ctx, a):
    return ctx.db.longdocs.read(a['doc'], a.get('start') or 0, a.get('chars') or 0)


async def h_mail_list(ctx, a):
    rows = C.mail_list(ctx.db, a.get("folder", "inbox"), a.get("limit", 10), bool(a.get("unread_only")),
                       a.get("account"))
    if not rows:
        return "No messages."
    return "\n".join(f"[{r['id']}] {'[' + r['account'] + '] ' if r['account'] else ''}"
                     f"{r['received_at']} {'(unread) ' if r['unread'] else ''}{r['sender']} — "
                     f"{filter_sensitive_email(r['subject'])[0]}" for r in rows)


async def h_mail_read(ctx, a):
    row = C.mail_read(ctx.db, a["id"])
    if not row:
        return f"No message with id {a['id']}."
    ctx.refs.append(f"mail:{row['id']}")
    body, n = filter_sensitive_email(row["body"])
    subject, n2 = filter_sensitive_email(row["subject"])
    n += n2
    note = f"\n({n} one-time code/sensitive link(s) were filtered out for your safety)" if n else ""
    return f"From: {row['sender']}\nTo: {row['recipient']}\nSubject: {subject}\n\n{body}{note}"


async def h_mail_send(ctx, a):
    mid = C.mail_send(ctx.db, a["to"], a.get("subject", ""), a.get("body", ""))
    return f"Email sent to {a['to']} (id {mid})."


async def h_calendar_list(ctx, a):
    rows = C.calendar_list(ctx.db, a.get("days", 14))
    if not rows:
        return "Nothing on the calendar."
    return "\n".join(f"[{r['id']}] {r['start'].replace('T', ' ')}–{r['end'][11:]} {r['title']}"
                     + (f" @ {r['location']}" if r["location"] else "") for r in rows)


async def h_calendar_create(ctx, a):
    eid = C.calendar_create(ctx.db, a["title"], a["start"], a.get("end"), a.get("location", ""))
    return f"Event '{a['title']}' created (id {eid})."


async def h_web_fetch(ctx, a):
    host = (urlparse(a["url"]).hostname or "").rstrip(".")
    inject = lambda v: ctx.sentinel.inject_credentials(str(v), host)  # noqa: E731
    url = inject(a["url"])
    headers = {k: inject(v) for k, v in (a.get("headers") or {}).items()}
    body = inject(a["body"]) if a.get("body") is not None else None
    out = await C.web_fetch(url, headers=headers, method=str(a.get("method", "GET")).upper(), body=body,
                            start=max(int(a.get("start") or 0), 0), max_chars=max(6000, C.NESTED_FETCH_CHARS.get()),
                            **({"links": True} if a.get("links") else {}))
    if browser.looks_like_shell(a["url"], out):
        out += ("\n\n(This site shows its content only with JavaScript or after login, so this fetch can't read it: "
                "use browser_read on the same URL instead.)")
    # Never hand real credentials back to the model, even if the site echoes them.
    return ctx.sentinel.redact_secrets(out.replace(url, a["url"]))


async def h_web_search(ctx, a):
    from . import websearch
    return await websearch.search(str(a["query"])[:200], min(max(int(a.get("limit") or 8), 1), 10))


async def _h_tool_search(ctx: RunContext, a: dict) -> str:
    from .middleware.deferred_tools import h_tool_search
    return await h_tool_search(ctx, a)


def search_action(ctx: RunContext, a: dict) -> Action:
    """Its own method, so a grant for fetching from the search host never covers what a search sends; the approval
    card shows the query itself, not a percent-encoded URL."""
    from . import websearch
    query = str(a.get("query", ""))[:200]
    url = websearch.search_url(query)
    return Action("web", "search", "egress", target=url, purpose=f"Search the web for “{query}”",
                  params={"url": url, "query": query, "method": "GET"}, tainted=ctx.tainted, run_id=ctx.run_id,
                  task_id=ctx.task_id, http_method="GET", untrusted_seen=ctx.untrusted_seen, goal_id=ctx.goal_id)


async def h_plan_update(ctx, a):
    from . import planning
    if ctx.plan is None:
        return "No plan for this request: just carry on."
    out = planning.update(ctx.plan, int(a.get("step") or 0), str(a.get("status", "")), str(a.get("note", "")),
                          ctx.steps)
    planning.save(ctx.db, ctx, ctx.plan)
    return out


async def h_shop_search(ctx, a):
    hits = C.shop_search(a["query"])
    if not hits:
        return "No products found."
    return "\n".join(f"[{p['id']}] {p['name']} — ${p['price']:.2f} at {p['merchant']}" for p in hits)


async def h_shop_buy(ctx, a):
    order = C.shop_buy(ctx.db, a["item_id"], a.get("qty", 1))
    return (f"Order #{order['order_id']} placed: {order['qty']} x {order['item']} from {order['merchant']}, "
            f"${order['amount']:.2f}, paid with {order['card']}.")


def _buy_purpose(a: dict) -> str:
    item = C.shop_item(a.get("item_id", ""))
    if not item:
        return f"Buy unknown item {a.get('item_id')}"
    qty = int(a.get("qty", 1))
    return f"Buy {qty} x {item['name']} for ${item['price'] * qty:.2f}"


async def h_file_write(ctx, a):
    p = _safe_file(ctx, a["path"])
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(a["content"], encoding="utf-8")
    return f"Wrote {len(a['content'])} chars to files/{a['path']}."


async def h_file_read(ctx, a):
    p = _safe_file(ctx, a["path"])
    if not p.is_file():
        return f"No file files/{a['path']}."
    start = max(int(a.get("start") or 0), 0)
    text = p.read_text(encoding="utf-8")
    if start and start >= len(text):
        return f"(nothing from character {start + 1}: files/{a['path']} has {len(text)} characters)"
    return clip(text[start:], 8000, "Call file_read again with start={next} to read on.", start)


async def h_file_list(ctx, a):
    base = ctx.files_dir
    files = sorted(str(p.relative_to(base)).replace("\\", "/") for p in base.rglob("*") if p.is_file())
    return "\n".join(files) or "(no files)"


def _memory_store(ctx):
    from .memory import MemoryStore
    return MemoryStore(ctx.db, file=ctx.memory_dir / "user.md")


def request_user_words(ctx) -> tuple[list[str], list[int]]:
    """The user's own messages in the current request (back to the assistant's last reply): the only evidence a
    memory may be grounded in. Background runs have none."""
    if ctx.thread_id is None:
        return [], []
    texts, ids = [], []
    for m in ctx.db.all("SELECT id, role, kind, content FROM messages WHERE thread_id=? ORDER BY id DESC LIMIT 12",
                        (ctx.thread_id,)):
        if m["role"] == "user" and m["kind"] == "text":
            texts.append(m["content"])
            ids.append(m["id"])
        elif m["role"] != "user" and texts:  # anything Wise posted before them ends this request (a reply,
            break                            # a notice from a stopped run, a card)
    return texts[::-1], ids[::-1]


async def h_memory_read(ctx, a):
    name = a.get("file", "user.md")
    if not MEMORY_NAME.match(name):
        return "Invalid memory file name."
    if name == "user.md":
        from .memory import recall
        rows = _memory_store(ctx).active()
        own = [r for r in rows if not recall.outside(r)]
        other = [r for r in rows if recall.outside(r)]
        if other:
            _wf_label(ctx, untrusted=True, tainted=True)
        text = "".join(recall.line(r) + "\n" for r in own) + (recall.outside_block(other) if other else "")
        return text or "(no memories yet)"
    p = ctx.memory_dir / name
    return p.read_text(encoding="utf-8") if p.exists() else f"(memory file {name} is empty)"


async def h_memory_write(ctx, a):
    name = a.get("file", "user.md")
    if not MEMORY_NAME.match(name):
        return "Invalid memory file name (use lowercase like notes.md)."
    if name == "user.md":
        return _memory_write_user(ctx, a)
    from .memory.gate import is_permission, is_secret
    content = str(a.get("content", ""))
    if is_secret(content):  # the never-memory rules hold for every memory file, not only user.md
        return "Not saved: credentials never go into memory."
    if is_permission(content):
        return "Not saved: memory can't change what needs the user's OK."
    p = ctx.memory_dir / name
    p.parent.mkdir(parents=True, exist_ok=True)
    if a.get("mode", "append") == "replace":
        p.write_text(a["content"].rstrip() + "\n", encoding="utf-8")
    else:
        with p.open("a", encoding="utf-8") as f:
            f.write(f"- {a['content'].strip()}\n")
    ctx.db.log("memory", f"Updated memory file {name}", ctx.run_id)
    ctx.bus.publish("memory", file=name)
    return f"Saved to memory ({name})."


def _memory_write_user(ctx, a) -> str:
    """Memories about the user go through the gate (wisp/memory/gate.py): the model proposes, code decides."""
    store = _memory_store(ctx)
    words, msg_ids = request_user_words(ctx)
    if a.get("mode") == "replace":  # refused before approval (_need_memory_name); kept as a second line
        return "Not saved: user.md can't be rewritten whole; add facts one by one or use memory_forget."
    outcomes = [_judge_one(ctx, store, str(a.get("content", "")), words, msg_ids, a)]
    store.export()
    ctx.bus.publish("memory", file="user.md")
    return " ".join(outcomes) or "Memory unchanged."


def _judge_one(ctx, store, content, words, msg_ids, a) -> str:
    from .memory import decide
    content = re.sub(r"^\[m\d+\]\s*", "", content.strip())
    replaces = []
    for r in a.get("replaces") or []:
        try:
            replaces.append(int(str(r).lstrip("mM")))
        except ValueError:
            pass
    from .memory.consolidate import TRUST_CLASS
    # An update often restates the memory it replaces ("林夏，在上海做产品经理（已从杭州搬来）" for "在杭州做产品
    # 经理" + "我搬到上海了"): what the user said before counts as theirs, only for the memories named.
    known = [r["content"] for r in (store.get(i) for i in replaces)
             if r and r["status"] == "active" and TRUST_CLASS.get(r["trust"]) == "user"]
    v = decide(content, words, ctx.untrusted_seen or ctx.outside_read, store.forgotten_terms(), known)
    mid = store.apply(content, v, kind=str(a.get("kind", "fact")), source_thread=ctx.thread_id,
                      source_msgs=msg_ids, replaces=replaces, run_id=ctx.run_id, keys=a.get("keys") or ())
    ctx.db.log("memory", f"Memory {v.status}{f' (m{mid})' if mid else ''}: {v.reason}", ctx.run_id)  # no content
    if v.status == "reject":
        return f"Not saved: {v.reason}."
    if v.status == "candidate":
        return f"Not saved yet: {v.reason}; the user can confirm it in Settings → Memory."
    return f"Saved to memory (m{mid})." if mid else "Already remembered."


MEMORY_SEARCHES = 3


async def h_memory_search(ctx, a):
    """Long-term memories and earlier conversations that match the query. Conversation summaries come from their
    trusted lane only; the untrusted lane (what followed outside content) is shown wrapped as outside content."""
    from .memory import recall
    ctx.memory_searches += 1
    if ctx.memory_searches > MEMORY_SEARCHES:  # a real model kept rephrasing (13 searches for one question)
        return (f"Already searched memory {MEMORY_SEARCHES} times for this request. Answer with what was found; "
                "if it isn't there, say you don't remember it.")
    query = str(a.get("query", ""))
    store = _memory_store(ctx)
    rows = recall.relevant(store.active(), query, k=8, budget=900)
    rows += recall.relevant(store.list("archived"), query, k=3, budget=300)  # out of the prompt, not forgotten
    store.touch([r["id"] for r in rows], ctx.run_id, query=query[:120], via="memory_search")
    own = [r for r in rows if not recall.outside(r)]
    other = [r for r in rows if recall.outside(r)]
    out = ["Memories:\n" + ("\n".join(recall.line(r) for r in own) if own else "(none match)")
           + ("\n" + recall.outside_block(other) if other else "")]
    seen_outside = bool(other)
    sums = ctx.db.all("SELECT s.thread_id, t.title, s.trusted_summary, s.untrusted_summary FROM thread_summaries s "
                      "JOIN threads t ON t.id = s.thread_id WHERE s.thread_id != ? ORDER BY s.updated DESC LIMIT 200",
                      (ctx.thread_id or -1,))
    # Ranked on both lanes, but each is shown as what it is: `content` here is only for ranking, never printed.
    docs = [{"id": s["thread_id"], "kind": "", "title": s["title"], "trusted": s["trusted_summary"] or "",
             "untrusted": s["untrusted_summary"] or "",
             "content": (s["trusted_summary"] or "") + "\n" + (s["untrusted_summary"] or "")}
            for s in sums if s["trusted_summary"] or s["untrusted_summary"]]
    hits = recall.rank(docs, query)[:3]
    if hits:
        parts = []
        for _, d in hits:
            text = f"Conversation “{d['title']}”: {d['trusted'][:600]}"
            if d["untrusted"]:
                text += "\n" + wrap_untrusted("earlier conversation", d["untrusted"][:400])
            parts.append(text)
        seen_outside = seen_outside or any(d["untrusted"] for _, d in hits)
        out.append("Earlier conversations:\n" + "\n\n".join(parts))
    if seen_outside:  # outside content entered the context: what the run does next is checked as after a fetched page
        _wf_label(ctx, untrusted=True, tainted=True)
    return "\n\n".join(out)


async def h_memory_forget(ctx, a):
    store = _memory_store(ctx)
    ids = store.forget(str(a.get("query", "")), ctx.run_id)
    store.export()
    ctx.db.log("memory", f"Forgot {len(ids)} memories", ctx.run_id)  # not what: it was forgotten
    ctx.bus.publish("memory", file="user.md")
    return f"Forgot {len(ids)} memories; this topic won't be saved again unless the user asks." if ids else \
        "Nothing stored matched; noted not to save it."


# -- workflows (wisp/workflows.py) -------------------------------------------------------------------
def _wf(ctx, a) -> tuple[Any, dict | None]:
    eng = ctx.db.workflows
    try:
        return eng, eng.get(int(a.get("id")))
    except (TypeError, ValueError):
        return eng, None


def _wf_label(ctx, untrusted: bool, tainted: bool) -> None:
    """Results of workflow steps carry their labels into the run (and thread) that reads them."""
    if untrusted:
        ctx.untrusted_seen = True
    if tainted:
        ctx.tainted = True
    if ctx.thread_id is not None and (untrusted or tainted):
        ctx.db.update("threads", ctx.thread_id, **({"untrusted": 1} if untrusted else {}),
                      **({"tainted": 1} if tainted else {}))


def _wf_status(ctx, eng, wf) -> str:
    # Status includes model-written tasks and error messages, including unfinished/failed nodes.
    ns = eng.nodes(wf["id"])
    untrusted = bool(wf["untrusted"] or any(n["untrusted"] for n in ns))
    tainted = bool(wf["tainted"] or any(n["tainted"] for n in ns))
    _wf_label(ctx, untrusted, tainted)
    text = eng.status_text(wf["id"])
    return wrap_untrusted(f"workflow:{wf['id']}:status", text) if untrusted else text


def _wf_nodes_problem(a: dict) -> str | None:
    from .workflows import validate
    if not str(a.get("title") or "").strip():
        return "a workflow needs a title"
    return validate(a.get("nodes"))[1]


async def h_workflow_create(ctx, a):
    eng = ctx.db.workflows
    try:
        wid = eng.create(a.get("title", ""), a.get("nodes"), a.get("budget_tokens"), thread_id=ctx.thread_id,
                         tainted=ctx.tainted, untrusted=ctx.untrusted_seen, request=ctx.request or None)
    except ValueError as e:
        return f"ERROR: {e}"
    wf = eng.get(wid)
    head = f"Started workflow #{wid}."
    if wf["review"]:
        head += " It waits for the user to approve the plan (a card in the chat) before any step runs."
    return head + "\n" + eng.status_text(wid)


async def h_workflow_status(ctx, a):
    eng, wf = _wf(ctx, a)
    if not wf:
        return "ERROR: no such workflow"
    return _wf_status(ctx, eng, wf)


async def h_workflow_wait(ctx, a):
    eng, wf = _wf(ctx, a)
    if not wf:
        return "ERROR: no such workflow"
    try:
        t = min(max(float(a.get("timeout", 60)), 0.0), 120.0)
    except (TypeError, ValueError):
        t = 60.0
    wf = await eng.wait(wf["id"], t)
    status = _wf_status(ctx, eng, wf)
    if wf["status"] == "waiting":
        return status + "\nTell the user to approve or cancel the plan card in the chat."
    if wf["status"] not in ("done", "failed", "cancelled"):
        return (f"Still running after {int(t)}s; it keeps going in the background and the user gets the result "
                f"when it finishes.\n" + status)
    leaves = eng.leaves(wf["id"])
    _wf_label(ctx, any(n["untrusted"] for n in leaves if n["status"] == "done"),
              any(n["tainted"] for n in leaves if n["status"] == "done"))
    return eng.report(wf["id"])


async def h_workflow_result(ctx, a):
    eng, wf = _wf(ctx, a)
    if not wf:
        return "ERROR: no such workflow"
    n = eng.node(wf["id"], str(a.get("node", "")))
    if not n:
        return "ERROR: no such step in this workflow"
    _wf_label(ctx, bool(wf["untrusted"] or n["untrusted"]), bool(wf["tainted"] or n["tainted"]))
    if n["status"] != "done":
        text = f"Step {n['node_id']} is {n['status']}" + (f": {n['error']}" if n["error"] else "")
        return wrap_untrusted(f"workflow:{wf['id']}:{n['node_id']}", text) if ctx.untrusted_seen else text
    _wf_label(ctx, bool(n["untrusted"]), bool(n["tainted"]))
    return wrap_untrusted(f"workflow:{wf['id']}:{n['node_id']}", n["result"]) if n["untrusted"] else n["result"]


async def h_workflow_cancel(ctx, a):
    eng, wf = _wf(ctx, a)
    if not wf:
        return "ERROR: no such workflow"
    await eng.cancel(wf["id"])
    return _wf_status(ctx, eng, eng.get(wf["id"]))


async def h_remind(ctx, a):
    from . import reminders
    try:
        rows = reminders.create(ctx.db, a.get("text"), a.get("when"), a.get("repeat") or "",
                                untrusted=ctx.untrusted_seen, thread_id=ctx.thread_id)
    except ValueError as e:
        return f"ERROR: {e}"
    ctx.bus.publish("reminders")
    return "\n".join(f"Reminder #{r['id']} set: {reminders.describe(ctx.db, r)}: {r['text']}" for r in rows)


async def h_reminder_list(ctx, a):
    from . import reminders
    return reminders.listing(ctx.db) + removed_block(ctx.db, "reminder")


async def h_reminder_cancel(ctx, a):
    from . import reminders
    ids = _reminder_ids(a)
    rows = {i: ctx.db.get("reminders", i) for i in ids}
    done = [i for i in ids if reminders.cancel(ctx.db, i)]
    for i in done:
        note_removed(ctx.db, "reminder", rows[i]["text"], ctx.run_id)
    if not done:
        return "ERROR: no such pending reminder"
    ctx.bus.publish("reminders")
    missing = [i for i in ids if i not in done]
    return f"Cancelled reminder #{', #'.join(map(str, done))}." + (f" Not pending: {missing}" if missing else "")


def _reminder_ids(a: dict) -> list[int]:
    raw = a.get("ids") if a.get("ids") not in (None, "", []) else [a.get("id")]
    out = []
    for v in raw if isinstance(raw, list) else [raw]:
        try:
            if int(v) not in out:
                out.append(int(v))
        except (TypeError, ValueError):
            pass
    return out[:100]


def _need_reminder(a: dict) -> str | None:
    if not str(a.get("text") or "").strip():
        return "what should the reminder say?"
    if not str(a.get("when") or "").strip():
        return "when? e.g. '+10m', '18:30', 'tomorrow 8:00'"
    return None


def _need_reminder_ids(a: dict) -> str | None:
    return None if _reminder_ids(a) else "which reminder? give id or ids"


def _remind_title(a: dict) -> str:
    rep = f", repeat {a.get('repeat')}" if a.get("repeat") else ""
    return f"Remind you ({a.get('when')}{rep}): “{str(a.get('text', ''))[:120]}”"


async def h_todo_list(ctx, a):
    from . import todos
    return todos.listing(ctx.db, bool(a.get("include_done")))


async def h_todo_add(ctx, a):
    from . import todos
    try:
        row = todos.add(ctx.db, a.get("text"), a.get("due", ""), source="agent", untrusted=ctx.untrusted_seen)
    except ValueError as e:
        return f"ERROR: {e}"
    ctx.bus.publish("todos")
    return f"Added to-do #{row['id']}: {row['text']}" + (f" (due {row['due']})" if row["due"] else "") + \
        ". It shows on the user's desktop to-do board."


async def h_todo_done(ctx, a):
    from . import todos
    try:
        row = todos.update(ctx.db, int(a["id"]), {"done": a.get("done", True) is not False})
    except KeyError:
        return f"ERROR: no to-do #{a['id']}."
    ctx.bus.publish("todos")
    return f"To-do #{row['id']} marked {'done' if row['done'] else 'open'}."


async def h_proactive_prefs(ctx, a):
    from . import proactive
    s = proactive.get(ctx.db)
    change = {}
    for key in ("likes", "dislikes"):
        text = re.sub(r"\s+", " ", str(a.get(key) or "")).strip()
        if text:
            joined = f"{s[key]}; {text}" if s[key] and a.get("mode") != "replace" else text
            change[key] = joined[-proactive.PREF_CHARS:]
    if isinstance(a.get("lookback"), bool):
        change["lookback"] = a["lookback"]
    if not change:
        return "Nothing to change."
    s = proactive.put(ctx.db, change)
    ctx.db.log("settings", "Updated proactive preferences", ctx.run_id)
    return f"Saved. Wants: {s['likes'] or '-'} | Doesn't want: {s['dislikes'] or '-'} | Look-back: {s['lookback']}"


async def h_image_read(ctx, a):
    """An image in the workspace (one the user attached in chat), answered by the vision model. Tall images (long
    phone screenshots) are read in overlapping pieces; region zooms into part of it; mode=ocr transcribes text."""
    try:
        p = _safe_file(ctx, str(a.get("path", "")))
    except ValueError as e:
        return f"ERROR: {e}"
    if not p.is_file():
        return f"No file files/{a.get('path')}."
    region = None
    if a.get("region"):
        try:
            region = tuple(float(x) for x in str(a["region"]).replace("%", "").split(","))
            assert len(region) == 4
        except (ValueError, AssertionError):
            return "ERROR: region is left,top,right,bottom in percent of the image, e.g. 0,60,50,100"
    brain = getattr(ctx.db, "brain", None)
    if brain is None:
        return "ERROR: no vision model is configured"
    raw = p.read_bytes()
    try:
        w, h = vision.size(raw)
    except Exception:
        return "ERROR: not an image this can open; read documents with file_read"
    ocr = a.get("mode") == "ocr"
    question = str(a.get("question") or ("" if ocr else "Describe this image and read all of its text exactly."))
    try:
        answer, usage = await vision.look(brain, raw, question, ocr=ocr, region=region)
    except ValueError as e:
        return f"ERROR: {e}"
    except Exception as e:
        return f"ERROR: the vision model failed ({type(e).__name__})"
    ctx.db.insert("brain_usage", ts=ctx.db.clock.now(), run_id=ctx.run_id, thread_id=ctx.thread_id, role="vision",
                  brain=getattr(brain, "label", getattr(brain, "name", "brain")),
                  prompt_tokens=int(usage.get("prompt_tokens", 0)), completion_tokens=int(usage.get("completion_tokens", 0)),
                  reason="image_read")
    if not answer:
        return "ERROR: no answer about the image"
    where = f", region {a['region']}" if region else ""
    return f"(files/{a.get('path')}, {w}x{h}{where}: {'its text' if ocr else 'what it shows'}, from the vision model)\n{answer}"


async def h_screen_look(ctx, a):
    import asyncio
    try:
        png = await asyncio.to_thread(vision.capture_screen)
    except RuntimeError as e:
        return f"ERROR: {e}"
    brain = getattr(ctx.db, "brain", None)
    if brain is None:
        return "ERROR: no vision model is configured"
    try:
        answer, usage = await vision.describe(brain, png, str(a.get("question", "")))
    except Exception as e:
        return f"ERROR: the vision model failed ({type(e).__name__})"
    ctx.db.insert("brain_usage", ts=ctx.db.clock.now(), run_id=ctx.run_id, thread_id=ctx.thread_id, role="vision",
                  brain=getattr(brain, "label", getattr(brain, "name", "brain")),
                  prompt_tokens=int(usage.get("prompt_tokens", 0)), completion_tokens=int(usage.get("completion_tokens", 0)),
                  reason="screen_look")
    ctx.db.log("tool", "Looked at your screen", ctx.run_id)
    return f"(what the screen shows, described by the vision model)\n{answer}" if answer else "ERROR: no answer about the image"


# -- computer control -------------------------------------------------------------------
COMPUTER_ACTIONS = ("click", "double_click", "right_click", "type", "key", "scroll", "open_app")
COMPUTER_CAP = 40  # computer actions per run
COMPUTER_SETTLE = 0.6  # seconds for the window to react before reading it again
COMPUTER_OPEN_WAIT = 5  # after open_app, read the screen up to this many times until the new window is there
COMPUTER_FRESH = 600  # seconds a look stays good for acting on (a background approval may come hours later)
CLICKS = {"click": ("left", False, "click"), "double_click": ("left", True, "double-click"),
          "right_click": ("right", False, "right-click")}
_clock = time.monotonic


def _q(text: str, limit: int = 60) -> str:
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    return text if len(text) <= limit else text[:limit - 1] + "…"


def format_items(items: list[dict]) -> str:
    if not items:
        return "(no clickable or editable controls found in this window)"
    out = []
    for it in items:
        extra = (" (password field)" if it.get("password") else "") + ("" if it.get("enabled", True) else " (disabled)")
        if it['type'] == 'Hyperlink' and str(it.get('value', '')).startswith(('https://', 'http://')):
            extra += f" → {it['value']}"
        out.append(f"[{it['id']}] {it['type']} “{it['name']}” at {it['x']},{it['y']}{extra}")
    return "\n".join(out)


def computer_plan(ctx: RunContext, a: dict) -> dict:
    """Resolve a computer_act call into what will happen. Raises ValueError with a message for the model."""
    act = a.get("action")
    if act not in COMPUTER_ACTIONS:
        raise ValueError(f"action must be one of {', '.join(COMPUTER_ACTIONS)}")
    win = ctx.screen_window
    el = None
    if a.get("element") is not None:
        try:
            eid = int(a["element"])
        except (TypeError, ValueError):
            raise ValueError("element must be a number from the computer_look list")
        el = next((it for it in ctx.screen_items or [] if it["id"] == eid), None)
        if el is None:
            raise ValueError(f"unknown element {eid}: call computer_look first")
    plan = {"action": act, "element": el, "password": bool(el and el.get("password")), "x": None, "y": None,
            "hwnd": ctx.screen_hwnd, "pid": ctx.screen_pid}
    if act == "open_app":
        plan["app"] = computer.check_app(a.get("app"))
        plan["desc"] = f"open the program “{plan['app']}”"
        return plan
    # Everything else goes to the window the last look listed, so the card can name it and the step can't land
    # anywhere else (least of all on Wisp, which is in front right after the user clicks Allow).
    if not ctx.screen_hwnd or not ctx.screen_pid:
        raise ValueError("no window to act on yet: call computer_look first")
    age = _clock() - ctx.screen_seen
    if age > COMPUTER_FRESH:
        raise ValueError(f"the last look was {int(age // 60)} minutes ago and the screen may have changed: "
                         "call computer_look again")
    window = f"the window “{_q(win) or '(untitled)'}”"
    where = f"“{_q(el['name'])}” ({el['type']}) in “{_q(win)}”" if el else window
    if el is not None:
        plan["x"], plan["y"] = el["x"], el["y"]
    if act in CLICKS:
        if el is None:
            try:
                plan["x"], plan["y"] = int(a.get("x")), int(a.get("y"))
            except (TypeError, ValueError):
                raise ValueError("give an element id from computer_look (or x and y)")
            where = f"the point {plan['x']},{plan['y']} in {window}"
        computer.click_script(plan["x"], plan["y"], hwnd=plan["hwnd"], pid=plan["pid"], own=[])  # range check
        plan["desc"] = f"{CLICKS[act][2]} {where}"
    elif act == "type":
        # The card shows every character that will be typed, with Enter/Tab presses made visible, and the
        # grant target is this full text: a grant never covers different text that merely starts the same way.
        plan["text"] = computer.check_text(a.get("text"))
        shown = computer.shown_text(plan["text"])
        notes = [f"{mark} presses {key}: {shown.count(mark)}"
                 for mark, key in ((computer.ENTER_MARK, "Enter"), (computer.TAB_MARK, "Tab")) if mark in shown]
        plan["desc"] = f"type “{shown}” into {where}" + (f" ({', '.join(notes)})" if notes else "")
    elif act == "key":
        computer.key_codes(a.get("keys"))
        plan["keys"] = str(a["keys"]).strip().lower()
        plan["desc"] = f"press {plan['keys']} in {window}"
    else:
        try:
            n = int(a.get("amount"))
        except (TypeError, ValueError):
            raise ValueError("amount must be a whole number (positive scrolls up)")
        computer.scroll_script(n, hwnd=plan["hwnd"], pid=plan["pid"], own=[])  # range check
        plan["amount"] = n
        plan["desc"] = f"scroll {'up' if n > 0 else 'down'} {abs(n)} in {where}"
    return plan


def _computer_check(ctx: RunContext, a: dict) -> str | None:
    if ctx.computer_actions >= COMPUTER_CAP:
        return (f"you have used {COMPUTER_CAP} computer actions in this run, the limit. Stop now and tell the user "
                "what you did and what is left.")
    try:
        computer_plan(ctx, a)
    except ValueError as e:
        return str(e)
    return None


def computer_action(ctx: RunContext, a: dict) -> Action:
    try:
        plan = computer_plan(ctx, a)
    except ValueError as e:  # _computer_check stops this before Sentinel; keep the request readable anyway
        plan = {"desc": f"{a.get('action')} ({e})", "password": False}
    params = dict(a)
    params.update(hwnd=ctx.screen_hwnd, pid=ctx.screen_pid, control=plan.get('element') or {},
                  process=ctx.screen_process, foreground=bool(ctx.foreground_window))
    if plan["password"]:
        params["password"] = True
    return Action("computer", str(a.get("action")), "write", target=plan["desc"],
                  purpose=plan["desc"][:1].upper() + plan["desc"][1:], params=params, tainted=ctx.tainted,
                  run_id=ctx.run_id, task_id=ctx.task_id, untrusted_seen=ctx.untrusted_seen, goal_id=ctx.goal_id)


def foreground_action(ctx, a):
    return Action('computer', 'browse', 'write', target=a['url'],
                  purpose=f"改用前台，在你的 {'Edge' if ctx.foreground_window.get('process') == 'msedge' else 'Chrome'} "
                          f"窗口（{ctx.foreground_window.get('hwnd')}）里看 {a['url']}？仅本次任务、此窗口、20 分钟，只读浏览。",
                  params={**ctx.foreground_window, 'url': a['url'], 'thread_id': ctx.thread_id}, run_id=ctx.run_id,
                  task_id=ctx.task_id, goal_id=ctx.goal_id)


async def h_computer_browse(ctx, a):
    if not ctx.sentinel.browser_session(ctx.run_id):
        return 'DENIED: 前台浏览未获授权或已过期'
    return await h_computer_look(ctx, {})


def computer_look_action(ctx, a):
    session = ctx.sentinel.browser_session(ctx.run_id)
    if session or ctx.foreground_window:
        win = session or ctx.foreground_window
        return Action('computer', 'look', 'read', params={'hwnd': win['hwnd'], 'pid': win['pid'], 'foreground': True},
                      run_id=ctx.run_id, task_id=ctx.task_id, goal_id=ctx.goal_id)
    return Action('screen', 'capture', 'read', target='screen',
                  purpose=f"Take a screenshot and look at: {str(a.get('question') or 'your screen')[:150]}",
                  run_id=ctx.run_id, task_id=ctx.task_id, goal_id=ctx.goal_id)


def foreground_check(ctx, found):
    session = ctx.sentinel.browser_session(ctx.run_id)
    if not session:
        raise ValueError('前台授权已过期，请停止并等待用户重新发起任务')
    if (found.get('hwnd'), found.get('pid'), found.get('process')) != (session['hwnd'], session['pid'], session['process']):
        raise ValueError('浏览器窗口已改变，已停止')
    url = found.get('url', '')
    if url and '://' not in url:
        url = 'https://' + url
    site, requested = browser.find_site(ctx.db, url), browser.find_site(ctx.db, session['url'])
    if not site or not requested or site['id'] != requested['id'] or site['state'] == 'paused':
        raise ValueError('请用户在已授权窗口打开请求的网站；不能读取其他网站')
    if reason := ctx.sentinel.check_egress(url):
        raise ValueError(reason)
    text = ' '.join(it['name'] for it in found['items'])
    if browser.needs_user(url, text):
        ctx.sentinel._browser_sessions.pop(ctx.run_id, None)
        raise ValueError('需要用户自行登录或验证，前台读取已停止')


async def _computer_elements(ctx: RunContext) -> tuple[str, str]:
    """(window, numbered list) for the window to operate (the foreground one, never Wisp's own); remembered on the
    run for computer_act together with its handle and process id."""
    import asyncio
    ctx.screen_items, ctx.screen_window, ctx.screen_hwnd, ctx.screen_pid = [], "", 0, 0
    try:
        session = ctx.sentinel.browser_session(ctx.run_id)
        if ctx.foreground_window and not session:
            raise ValueError('前台授权已过期，请停止')
        found = await asyncio.to_thread(computer.elements, session['hwnd'], session['pid']) if session else await asyncio.to_thread(computer.elements)
        if session:
            foreground_check(ctx, found)
    except (RuntimeError, ValueError) as e:
        return "", f"(couldn't list the window's controls: {e})"
    if not found.get("hwnd") or not found.get("pid"):
        return "", ("(no window to operate: only Wisp's own windows are open. Use open_app, or ask the user to open "
                    "the program)")
    ctx.screen_items, ctx.screen_window = found["items"], found["window"]
    ctx.screen_hwnd, ctx.screen_pid, ctx.screen_seen = int(found["hwnd"]), int(found["pid"]), _clock()
    ctx.screen_process = found.get('process', '')
    listing = format_items(found['items'])
    if session:
        listing = f"Current page URL: {found['url']}\n{listing}"
    return found["window"], listing


def _desktop_label(ctx) -> str:
    task = ctx.db.get("tasks", ctx.task_id) if ctx.task_id else None
    goal = ctx.db.get("goals", ctx.goal_id) if ctx.goal_id else None
    return f"“{(task or goal or {}).get('title')}”" if (task or goal) else "a chat"


async def h_computer_look(ctx, a):
    import asyncio
    if not await computer.acquire_desktop(ctx.run_id, _desktop_label(ctx)):
        return f"ERROR: the desktop is in use by {computer.desktop_holder()}; wait for it to finish, then try again"
    try:
        session = ctx.sentinel.browser_session(ctx.run_id)
        if ctx.foreground_window and not session:
            return 'DENIED: 前台授权已过期，请停止'
        if session:
            found = await asyncio.to_thread(computer.elements, session['hwnd'], session['pid'])
            foreground_check(ctx, found)
            png = await asyncio.to_thread(computer.capture_window, session['hwnd'], session['pid'])
        else:
            png = await asyncio.to_thread(vision.capture_screen)
    except (RuntimeError, ValueError) as e:
        return f"ERROR: {e}"
    window, listing = await _computer_elements(ctx)
    if ctx.foreground_window and not ctx.sentinel.browser_session(ctx.run_id):
        return 'DENIED: 前台授权已结束，停止读取和截图发送'
    answer = ""
    brain = getattr(ctx.db, "brain", None)
    if brain is not None:
        try:
            answer, usage = await vision.describe(brain, png, str(a.get("question") or ""))
            ctx.tokens += int(usage.get("prompt_tokens", 0)) + int(usage.get("completion_tokens", 0))
            ctx.db.insert("brain_usage", ts=ctx.db.clock.now(), run_id=ctx.run_id, thread_id=ctx.thread_id,
                          role="vision", brain=getattr(brain, "label", getattr(brain, "name", "brain")),
                          prompt_tokens=int(usage.get("prompt_tokens", 0)),
                          completion_tokens=int(usage.get("completion_tokens", 0)), reason="computer_look")
        except Exception as e:
            answer = f"(the vision model failed: {type(e).__name__})"
    ctx.db.log("tool", "Looked at your screen", ctx.run_id)
    return (f"(what the screen shows, described by the vision model)\n{answer or '(no description)'}\n\n"
            f"Window your steps go to: “{window}”\nControls (use the [id] as element in computer_act):\n{listing}")


async def h_computer_act(ctx, a):
    import asyncio
    from .sentinel import COMPUTER_STOPPED
    if ctx.sentinel.computer_stopped():  # the emergency stop may have come while the approval card was open
        return f"DENIED: {COMPUTER_STOPPED}"
    if not await computer.acquire_desktop(ctx.run_id, _desktop_label(ctx)):
        return f"ERROR: the desktop is in use by {computer.desktop_holder()}; wait for it to finish, then try again"
    try:
        plan = computer_plan(ctx, a)
    except ValueError as e:
        return f"ERROR: {e}"
    act, el = plan["action"], plan["element"]
    action = computer_action(ctx, a)
    if reason := ctx.sentinel.browser_control_denial(action.params):
        return 'DENIED: ' + reason
    session = ctx.sentinel.browser_session(ctx.run_id)
    if ctx.foreground_window and not session:
        return 'DENIED: 前台授权已过期，请停止'
    if session:
        if ctx.sentinel.evaluate(action).verdict != 'allow':
            return 'DENIED: 前台授权不允许这个操作'
        try:
            found = await asyncio.to_thread(computer.elements, session['hwnd'], session['pid'])
            foreground_check(ctx, found)
        except (RuntimeError, ValueError) as exc:
            return 'DENIED: ' + str(exc)
    win = {"hwnd": plan["hwnd"], "pid": plan["pid"]}
    # A listed control is re-checked at its spot right before the click (same type and name), so a page that swaps
    # a different button in after the look gets nothing.
    target = {"name": el["name"], "kind": el["type"]} if el else {}
    if session and el and el.get('value'):
        target['value'] = el['value']
    ctx.computer_actions += 1
    try:
        if act in CLICKS:
            button, double, _ = CLICKS[act]
            await asyncio.to_thread(computer.click, plan["x"], plan["y"], button, double, **win, **target)
        elif act == "type":
            if session:
                await asyncio.to_thread(computer.search_input, plan['text'], el, **win)
            else:
                if el is not None:  # focus the field first
                    await asyncio.to_thread(computer.click, plan["x"], plan["y"], **win, **target)
                await asyncio.to_thread(computer.type_text, plan["text"], **win)
        elif act == "key":
            if session:
                await asyncio.to_thread(computer.search_input, None, el, **win)
            else:
                await asyncio.to_thread(computer.press, plan["keys"], **win)
        elif act == "scroll":
            await asyncio.to_thread(computer.scroll, plan["amount"], **win, x=plan["x"], y=plan["y"])
        else:
            if not plan["hwnd"]:  # no look yet: note what is in front now, to tell when the new window appears
                await _computer_elements(ctx)
                plan["hwnd"] = ctx.screen_hwnd
            await asyncio.to_thread(computer.open_app, plan["app"])
    except computer.PasswordFieldError:
        return "DENIED: type passwords yourself (the focused field is a password field)"
    except computer.OwnWindowError as e:
        ctx.screen_hwnd = 0
        return f"DENIED: Wisp never operates its own windows ({e}). Nothing was done."
    except computer.ScreenChangedError as e:
        ctx.screen_hwnd = 0
        return f"ERROR: {e}. Nothing was done; call computer_look again."
    except (RuntimeError, ValueError) as e:
        return f"ERROR: {e}"
    ctx.db.log("tool", f"Computer: {plan['desc']}", ctx.run_id)
    before = plan["hwnd"]
    for _ in range(COMPUTER_OPEN_WAIT if act == "open_app" else 1):
        await asyncio.sleep(COMPUTER_SETTLE)
        window, listing = await _computer_elements(ctx)
        if act != "open_app" or (ctx.screen_hwnd and ctx.screen_hwnd != before):
            break  # a program that was just opened can take a moment to show its window
    return (f"Done: {plan['desc']}. Check the result before the next step.\n\nWindow your steps go to now: "
            f"“{window}”\nControls (use the [id] as element in computer_act):\n{listing}")


async def h_avatar_get(ctx, a):
    p = ctx.db.profile()
    if a.get("id") is not None:
        row = ctx.db.get("avatars", int(a["id"]))
        if row is None:
            return f"No avatar #{a['id']}."
        if row["kind"] != "svg":
            return f"Avatar #{row['id']} is an uploaded picture; it can't be edited as SVG. Draw a new one instead."
        text = f"Avatar #{row['id']} ({row['prompt']}):\n{row['content']}"
        return wrap_untrusted(f"avatar:{row['id']}", text) if row["untrusted"] else text
    rows = ctx.db.all("SELECT * FROM avatars ORDER BY id DESC LIMIT 8")
    lines = [f"Name: {p['name']}. Emoji fallback: {p['avatar']}.",
             f"Active avatar: #{p['avatar_id']}" if p.get("avatar_id") else "Active avatar: the emoji (no picture)."]
    lines += [f"- #{r['id']} {'(active) ' if r['id'] == p.get('avatar_id') else ''}{r['kind']}, by {r['source']}: "
              f"{r['prompt'] or '(no description)'}" for r in rows]
    text = "\n".join(lines)
    return wrap_untrusted("avatar:list", text) if any(r["untrusted"] for r in rows) else text


async def _avatar_candidate(ctx, a, parent_id=None):
    try:
        svg = AV.sanitize_svg(a.get("svg", ""))
    except ValueError as e:
        return f"ERROR: {e}. Send a complete <svg> using basic shapes (path, circle, ellipse, rect, polygon, gradients)."
    prompt = str(a.get("prompt", "")).strip()[:300]
    aid = AV.create(ctx.db, "svg", "image/svg+xml", svg, prompt, parent_id, ctx.untrusted_seen)
    if ctx.post:
        ctx.post("avatar", prompt or "New avatar", {"avatar_id": aid})
    ctx.db.log("avatar", f"Drew avatar candidate #{aid}", ctx.run_id)
    ctx.bus.publish("avatars")
    return (f"Avatar candidate #{aid} is shown to the user. It is NOT active yet: call avatar_set with id {aid} "
            "only if the user asked to switch, or let them click “Use this avatar”.")


async def h_avatar_create(ctx, a):
    return await _avatar_candidate(ctx, a)


async def h_avatar_edit(ctx, a):
    base = ctx.db.get("avatars", int(a.get("id", 0)))
    if base is None:
        return f"ERROR: no avatar #{a.get('id')} to edit."
    return await _avatar_candidate(ctx, a, base["id"])


async def h_avatar_set(ctx, a):
    try:
        AV.activate(ctx.db, int(a["id"]))
    except KeyError:
        return f"ERROR: no avatar #{a['id']}."
    ctx.db.log("avatar", f"Switched to avatar #{a['id']}", ctx.run_id)
    ctx.bus.publish("profile")
    return f"Avatar #{a['id']} is now active everywhere (chat, sidebar, desktop pet)."


async def h_artifact_create(ctx, a):
    now = ctx.db.clock.now()
    aid = ctx.db.insert("artifacts", title=a["title"], kind=a.get("kind", "html"), content=a["content"],
                        thread_id=ctx.thread_id, created=now, updated=now)
    if ctx.post:
        ctx.post("artifact", a["title"], {"artifact_id": aid})
    ctx.bus.publish("artifact", id=aid)
    return f"Artifact #{aid} '{a['title']}' created and shared with the user."


async def h_artifact_update(ctx, a):
    row = ctx.db.get("artifacts", int(a["id"]))
    if not row:
        return f"No artifact {a['id']}."
    ctx.db.update("artifacts", row["id"], content=a["content"], updated=ctx.db.clock.now())
    ctx.bus.publish("artifact", id=row["id"])
    return f"Artifact #{row['id']} updated."


def create_goal(db: DB, title: str, steps: list[str] | None = None, category: str = "Personal",
                parent_id: int | None = None, notes: str = "", ongoing: bool = False) -> int:
    pos = (db.one("SELECT COALESCE(MAX(position), -1) + 1 AS p FROM goals WHERE parent_id IS ?", (parent_id,)) or {"p": 0})["p"]
    gid = db.insert("goals", parent_id=parent_id, title=title, notes=notes, category=category,
                    position=pos, created=db.clock.now(), ongoing=int(bool(ongoing) and parent_id is None))
    for i, s in enumerate(steps or []):
        db.insert("goals", parent_id=gid, title=s, category=category, position=i, created=db.clock.now())
    return gid


GOAL_TITLE_MAX, GOAL_NOTES_MAX, GOAL_STEPS_MAX = 200, 2000, 30
GOAL_NOTIFY_PER_DAY = 3


async def h_goal_create(ctx, a):
    steps = [str(x)[:GOAL_TITLE_MAX] for x in (a.get("steps") or [])][:GOAL_STEPS_MAX]
    gid = create_goal(ctx.db, str(a["title"])[:GOAL_TITLE_MAX], steps, str(a.get("category", "Personal"))[:40],
                      a.get("parent_id"), str(a.get("notes") or "")[:GOAL_NOTES_MAX], bool(a.get("ongoing")))
    ongoing = bool(ctx.db.get("goals", gid)["ongoing"])
    ctx.db.log("goal", f"Created {'ongoing ' if ongoing else ''}goal “{a['title']}” with {len(a.get('steps') or [])} steps",
               ctx.run_id, goal_id=gid)
    ctx.bus.publish("goals")
    return f"Goal #{gid} created" + (" (ongoing: it never completes; its budget is per week)." if ongoing else ".")


async def h_goal_update(ctx, a):
    row = ctx.db.get("goals", int(a["id"]))
    if not row:
        return f"No goal {a['id']}."
    changes = {}
    if a.get("title"):
        changes["title"] = str(a["title"])[:GOAL_TITLE_MAX]
    if a.get("status") in ("active", "done"):
        changes["status"] = a["status"]
        changes["completed"] = ctx.db.clock.now() if a["status"] == "done" else None
    if a.get("notes") is not None:
        changes["notes"] = str(a["notes"])[:GOAL_NOTES_MAX]
    ctx.db.update("goals", row["id"], **changes)
    ctx.bus.publish("goals")
    return f"Goal #{row['id']} updated."


async def h_goal_list(ctx, a):
    rows = ctx.db.all("SELECT * FROM goals ORDER BY parent_id IS NOT NULL, position")
    if not rows:
        return "No goals yet."
    out = []
    for g in [r for r in rows if r["parent_id"] is None]:
        out.append(f"[{g['id']}] {'✓ ' if g['status'] == 'done' else ''}{g['title']} ({g['category']})")
        for s in [r for r in rows if r["parent_id"] == g["id"]]:
            out.append(f"   [{s['id']}] {'✓' if s['status'] == 'done' else '○'} {s['title']}")
    return "\n".join(out)


def create_task(db: DB, title: str, instruction: str, every_minutes: int | None, goal_id: int | None = None,
                first_run_in: float | None = None, at: str = "", repeat: str = "") -> int:
    """Every N minutes, or at fixed clock times (`at`, on `repeat` days, daily by default; see wisp/repeat.py)."""
    if str(at or "").strip():
        from . import repeat as R
        days, times = R.parse_repeat(repeat or "daily"), R.parse_times(at)
        return db.insert("tasks", goal_id=goal_id, title=title, instruction=instruction, interval_minutes=1440,
                         next_run=R.next_due(days, times, db.clock.now(), db.clock, db), created=db.clock.now(),
                         repeat=days, times=",".join(times))
    every = max(1, int(every_minutes))
    return db.insert("tasks", goal_id=goal_id, title=title, instruction=instruction, interval_minutes=every,
                     next_run=db.clock.now() + (every * 60 if first_run_in is None else first_run_in),
                     created=db.clock.now())


def task_when(db: DB, t: dict) -> str:
    if t.get("repeat"):
        from .repeat import schedule_text
        return schedule_text(db, t["repeat"], t["times"])
    return f"every {t['interval_minutes']} min"


def _mcp_args(a: dict) -> dict:
    args = a.get("arguments")
    if isinstance(args, str):
        try:
            args = json.loads(args or "{}")
        except json.JSONDecodeError:
            raise ValueError("arguments must be a JSON object") from None
    if args is None:
        args = {}
    if not isinstance(args, dict):
        raise ValueError("arguments must be an object")
    return args


async def h_skill_load(ctx, a):
    from .skills import SkillError
    try:
        return ctx.db.skills.load(str(a.get("name", "")))
    except SkillError as e:
        return f"ERROR: {e}"


async def h_skill_read(ctx, a):
    from .skills import SkillError
    try:
        return ctx.db.skills.read(str(a.get("name", "")), str(a.get("path", "")))
    except SkillError as e:
        return f"ERROR: {e}"


async def h_mcp_tools(ctx, a):
    hub = ctx.db.mcp
    s = hub.server(str(a.get("server", "")))
    if not s or not s["enabled"]:
        return "ERROR: no such connected system. Connected: " + (", ".join(x["name"] for x in hub.servers()
                                                                       if x["enabled"]) or "none")
    rows = hub.tools(s["id"], include_off=False)
    if not rows:
        return f"{s['name']} has no tools loaded yet (the user can refresh it in Settings)."
    out = [f"{s['name']}: {s['description']}".rstrip(": ")]
    for t in rows:
        label = "read-only, runs freely" if t["mode"] == "read" else "changes things or not yet classified: needs the user's OK"
        out.append(f"- {t['name']} ({label}): {clip(t['description'], 300)}\n  arguments: {_schema_text(t['schema'])}")
    return "\n".join(out)


async def h_mcp_call(ctx, a):
    from .mcp_hub import MCPError, MCPUnknown
    server, tool = str(a["server"]), str(a["tool"])
    try:
        text, is_error = await ctx.db.mcp.call(server, tool, _mcp_args(a))
    except MCPUnknown as e:
        row = ctx.db.mcp.tool(server, tool)
        if row and row["mode"] == "read":
            return f"ERROR: {e}"
        ctx.db.log("mcp", f"{server}.{tool}: no answer, it may or may not have run", ctx.run_id)
        return (f"ERROR: {e}. The request reached {server}, so it is UNKNOWN whether {tool} ran and changed "
                "something. Do not call it again: check the current state with a read tool first, or tell the user "
                "it is unclear.")
    except (MCPError, ValueError) as e:
        return f"ERROR: {e}"
    return ("ERROR from the system: " if is_error else "") + text


def _mcp_action(ctx: RunContext, a: dict) -> Action:
    server, tool = str(a.get("server", "")), str(a.get("tool", ""))
    row = ctx.db.mcp.tool(server, tool) if getattr(ctx.db, "mcp", None) else None
    cls = "read" if row and row["mode"] == "read" else "write"
    try:
        shown = json.dumps(_mcp_args(a), ensure_ascii=False)[:200]
    except ValueError:
        shown = str(a.get("arguments"))[:200]
    return Action("mcp", f"{server}.{tool}", cls, target=f"{server}/{tool}", purpose=f"{server}: {tool} {shown}",
                  params=a, tainted=ctx.tainted, run_id=ctx.run_id, task_id=ctx.task_id,
                  untrusted_seen=ctx.untrusted_seen, goal_id=ctx.goal_id, source=ctx.source)


def _schema_text(raw: str, limit: int = 1200) -> str:
    """A tool's input schema for the model: the JSON itself when short; otherwise one entry per argument (name, type,
    required, allowed values, a short description), so a long schema loses descriptions, not arguments."""
    if len(raw) <= limit:
        return raw
    try:
        schema = json.loads(raw)
    except ValueError:
        return clip(raw, limit)
    props = schema.get("properties") if isinstance(schema, dict) else None
    if not isinstance(props, dict):
        return clip(raw, limit)
    required = set(schema.get("required") or [])
    parts = []
    for name, spec in props.items():
        spec = spec if isinstance(spec, dict) else {}
        kind = str(spec.get("type") or ("one of " + "/".join(map(str, spec["enum"][:8])) if spec.get("enum") else "any"))
        if spec.get("enum") and spec.get("type"):
            kind += " in " + "/".join(map(str, spec["enum"][:8]))
        desc = str(spec.get("description") or "")[:80]
        parts.append((f"{name}{' (required)' if name in required else ''}: {kind}", desc))
    text = "; ".join(p + (f" — {d}" if d else "") for p, d in parts)
    if len(text) > limit * 2:  # too long with descriptions: keep every argument, drop the descriptions
        text = "; ".join(p for p, _ in parts) + " (descriptions left out to keep the list short)"
    return clip(text, limit * 2, "mcp_call lists every argument name if one is wrong.")


def _check_mcp_args(ctx: RunContext, a: dict) -> str | None:
    """Arguments the tool doesn't declare are refused before the Sentinel (and before any approval card): servers
    usually drop unknown keys silently, so a misspelt name (target_position for target_position_type) would quietly
    lose what the user said. Missing required ones too: the SDK would only answer "Error executing tool"."""
    hub = getattr(ctx.db, "mcp", None)
    row = hub.tool(str(a.get("server", "")), str(a.get("tool", ""))) if hub else None
    if not row:
        return None  # unknown server or tool: the Sentinel refuses it with its own reason
    try:
        schema = json.loads(row["schema"] or "{}")
        args = _mcp_args(a)
    except ValueError:
        return None
    props = schema.get("properties") if isinstance(schema, dict) else None
    if not isinstance(props, dict) or schema.get("additionalProperties") not in (None, False):
        return None
    required = [k for k in schema.get("required") or [] if isinstance(k, str)]
    unknown = sorted(k for k in args if k not in props)
    missing = [k for k in required if k not in args]
    if not unknown and not missing:
        return None
    problems = ([f"unknown arguments: {', '.join(unknown)}"] if unknown else []) +                ([f"missing required: {', '.join(missing)}"] if missing else [])
    names = ", ".join(f"{k} (required)" if k in required else k for k in props)
    return f"{a.get('tool')}: {'; '.join(problems)}. Its arguments are: {names or 'none'}. Fix them and call again."


def _need_mcp(a: dict) -> str | None:
    if not str(a.get("server") or "").strip() or not str(a.get("tool") or "").strip():
        return "server and tool are required (see mcp_tools)"
    try:
        _mcp_args(a)
    except ValueError as e:
        return str(e)
    return None


async def h_task_schedule(ctx, a):
    try:
        tid = create_task(ctx.db, a["title"], a["instruction"], a.get("every_minutes"), a.get("goal_id"),
                          at=a.get("at") or "", repeat=a.get("repeat") or "")
    except ValueError as e:
        return f"ERROR: {e}"
    t = ctx.db.get("tasks", tid)
    when = task_when(ctx.db, t)
    ctx.db.log("task", f"Scheduled “{a['title']}” {when}", ctx.run_id, task_id=tid)
    ctx.bus.publish("tasks")
    from .reminders import when_text
    return f"Background task #{tid} scheduled: {when} (next run {when_text(ctx.db, t['next_run'])})."


async def h_task_list(ctx, a):
    rows = ctx.db.all("SELECT * FROM tasks ORDER BY next_run")
    out = "\n".join(f"[{t['id']}] {t['title']} — {task_when(ctx.db, t)}"
                     f"{'' if t['enabled'] else ' (paused by the user: leave it paused)'}" for t in rows) \
        or "No background tasks."
    return out + removed_block(ctx.db, "task")


REMOVED_DAYS = 30


def note_removed(db: DB, what: str, title: str, run_id: str | None = None) -> None:
    """Remember that a task or reminder was removed, so later lists can tell the model not to put it back."""
    db.log("removed", f"Removed {what} “{title}”", run_id, what=what, title=title)


def removed_block(db: DB, what: str) -> str:
    rows = db.all("SELECT ts, detail FROM activity WHERE kind='removed' AND ts>? ORDER BY id DESC LIMIT 10",
                  (db.clock.now() - REMOVED_DAYS * 86400,))
    titles = []
    for r in rows:
        d = r["detail"] if isinstance(r["detail"], dict) else {}
        if d.get("what") == what and d.get("title") and d["title"] not in titles:
            titles.append(d["title"])
    if not titles:
        return ""
    return ("\nRemoved recently (the user took these away; never set them up again unless they ask in their "
            "latest message): " + "; ".join(f"“{t}”" for t in titles))


async def h_task_cancel(ctx, a):
    tid = int(a["id"])
    if t := ctx.db.get("tasks", tid):
        note_removed(ctx.db, "task", t["title"], ctx.run_id)
    ctx.db.execute("DELETE FROM tasks WHERE id=?", (tid,))
    # Its subscriptions and grants go too, so a later task that reuses the id inherits nothing.
    ctx.db.execute("DELETE FROM subscriptions WHERE owner_kind='task' AND owner_id=?", (tid,))
    ctx.sentinel.forget_owner(task_ids=[tid])
    ctx.bus.publish("tasks")
    return f"Task {a['id']} cancelled."


async def h_space_create(ctx, a):
    now = ctx.db.clock.now()
    sid = ctx.db.insert("spaces", name=a["name"].strip(), instructions=(a.get("instructions") or "").strip(),
                        created=now)
    tid = ctx.db.insert("threads", title=a["name"].strip(), kind="side", space_id=sid, created=now)
    ctx.bus.publish("threads")
    return f"Space #{sid} “{a['name'].strip()}” created; its first chat is thread #{tid}."


def _need_space(a: dict) -> str | None:
    name = str(a.get("name") or "").strip()
    if not 1 <= len(name) <= 60:
        return "space name must be 1-60 characters"
    if len(str(a.get("instructions") or "")) > 4000:
        return "space instructions must be at most 4000 characters"
    return None


async def h_idea_add(ctx, a):
    iid = ctx.db.insert("ideas", title=a["title"], body=a.get("body", ""), prompt=a.get("prompt") or a["title"],
                        goal_id=a.get("goal_id"), source="agent", created=ctx.db.clock.now())
    ctx.bus.publish("ideas")
    return f"Idea #{iid} added to the Ideas tab."


async def h_ask_options(ctx, a):
    if ctx.post:
        ctx.post("options", a["question"], {"options": list(a["options"])[:6]})
    ctx.asked_user = True
    return "Question shown to the user. Stop here and wait for their reply."


async def h_secret_list(ctx, a):
    rows = ctx.db.all("SELECT name, host FROM secrets ORDER BY name")
    if not rows:
        return "No stored credentials."
    return "\n".join(f"{r['name']}: use token {ctx.sentinel.surrogate(r['name'])}"
                     + (f" (only valid for {r['host']})" if r["host"] else "") for r in rows)


# -- Goal Runner tools ------------------------------------------------------------------
GOAL_MIN_WAKE = 15 * 60  # seconds; the shortest gap between two wakes the agent may ask for
GOAL_MAX_HORIZON = 60 * 86400  # the farthest ahead a wake may be scheduled
WHEN_RE = re.compile(r"^\+?\s*(\d+(?:\.\d+)?)\s*(m|mins?|minutes?|h|hrs?|hours?|d|days?|w|weeks?)$", re.I)
UNIT_SECONDS = {"m": 60, "h": 3600, "d": 86400, "w": 604800}


def parse_when(when: str, now: float, tz=None) -> float:
    """'+30m', '+2h', '3d', '1 week' or an ISO date/time (in the user's time zone `tz`) -> epoch seconds.
    Raises ValueError if unusable."""
    w = str(when).strip()
    m = WHEN_RE.match(w)
    try:
        if m:
            return now + float(m.group(1)) * UNIT_SECONDS[m.group(2)[0].lower()]
        dt = datetime.fromisoformat(w)
        if dt.tzinfo is None and tz is not None:
            dt = dt.replace(tzinfo=tz)
        return dt.timestamp()
    except (OSError, OverflowError) as e:  # e.g. dates before 1970 on Windows
        raise ValueError(f"unusable time {w!r}") from e


def goal_log(db: DB, goal_id: int, kind: str, text: str, run_id: str | None = None,
             untrusted: bool = False, tainted: bool = True) -> int:
    """Append to a goal's progress log. untrusted marks text written after outside content was read."""
    return db.insert("goal_log", goal_id=goal_id, ts=db.clock.now(), run_id=run_id, kind=kind,
                     text=str(text)[:2000], untrusted=int(bool(untrusted)), tainted=int(bool(tainted)))


def _in_goal_run(ctx: RunContext) -> dict | None:
    return ctx.db.get("goals", ctx.goal_id) if ctx.goal_id is not None else None


def _mark_state(ctx: RunContext, goal: dict, **changes) -> None:
    """Update goal state; anything written after outside content was read keeps that label."""
    if ctx.untrusted_seen:
        changes["state_untrusted"] = 1
    ctx.db.update("goals", goal["id"], **changes)
    ctx.bus.publish("goals")


async def h_goal_log_progress(ctx, a):
    goal = _in_goal_run(ctx)
    if goal is None:
        return "ERROR: goal_log_progress only works while advancing a goal"
    goal_log(ctx.db, goal["id"], "progress", a["text"], ctx.run_id, ctx.untrusted_seen)
    if a.get("next_action") is not None:
        _mark_state(ctx, goal, next_action=str(a["next_action"])[:500])
    ctx.progress = True
    return "Logged. Future runs will see this entry."


async def h_goal_step_done(ctx, a):
    goal = _in_goal_run(ctx)
    if goal is None:
        return "ERROR: goal_step_done only works while advancing a goal"
    step = ctx.db.get("goals", int(a["step_id"]))
    if step is None or step["parent_id"] != goal["id"]:
        return f"ERROR: goal #{goal['id']} has no step {a['step_id']}"
    ctx.db.update("goals", step["id"], status="done", completed=ctx.db.clock.now())
    note = str(a.get("note") or "").strip()
    goal_log(ctx.db, goal["id"], "step_done", f"Step done: {step['title']}" + (f" — {note}" if note else ""),
             ctx.run_id, ctx.untrusted_seen)
    ctx.progress = True
    ctx.bus.publish("goals")
    return f"Step {step['id']} marked done."


async def h_goal_schedule_wake(ctx, a):
    goal = _in_goal_run(ctx)
    if goal is None:
        return "ERROR: goal_schedule_wake only works while advancing a goal"
    now = ctx.db.clock.now()
    try:
        at = parse_when(a["when"], now, ctx.db.clock.tz)
    except (ValueError, TypeError):
        return "ERROR: when must look like '+2h', '+3d' or an ISO time like 2030-01-05T09:00"
    note = ""
    if at < now + GOAL_MIN_WAKE:
        at, note = now + GOAL_MIN_WAKE, f" (moved to the minimum gap of {GOAL_MIN_WAKE // 60} minutes)"
    elif at > now + GOAL_MAX_HORIZON:
        at, note = now + GOAL_MAX_HORIZON, f" (capped at {GOAL_MAX_HORIZON // 86400} days ahead)"
    when = ctx.db.clock.local(at).isoformat(timespec="minutes")
    _mark_state(ctx, goal, next_wake_at=at)
    goal_log(ctx.db, goal["id"], "wake_scheduled", f"Next look at {when}: {str(a.get('reason') or '').strip()}",
             ctx.run_id, ctx.untrusted_seen)
    ctx.wake_scheduled = True
    return f"I'll wake up for this goal at {when}{note}."


async def h_goal_mark_blocked(ctx, a):
    goal = _in_goal_run(ctx)
    if goal is None:
        return "ERROR: goal_mark_blocked only works while advancing a goal"
    reason = str(a["reason"]).strip()[:500]
    _mark_state(ctx, goal, run_state="blocked", blockers=reason)
    goal_log(ctx.db, goal["id"], "blocked", reason, ctx.run_id, ctx.untrusted_seen)
    ctx.final_state = "blocked"
    return "Marked blocked. The user will be told; stop here."


async def h_goal_need_user(ctx, a):
    goal = _in_goal_run(ctx)
    if goal is None:
        return "ERROR: goal_need_user only works while advancing a goal"
    question = str(a["question"]).strip()[:1000]
    _mark_state(ctx, goal, run_state="waiting_user", blockers=question)
    goal_log(ctx.db, goal["id"], "need_user", question, ctx.run_id, ctx.untrusted_seen)
    ctx.final_state = "waiting_user"
    ctx.questions.append(question)
    return "Question saved for the user. Stop here; you'll be woken when they answer."


async def h_goal_complete(ctx, a):
    goal = _in_goal_run(ctx)
    if goal is None:
        return "ERROR: goal_complete only works while advancing a goal"
    if goal["ongoing"]:
        return ("ERROR: this goal is ongoing, so it doesn't complete. Log what changed, goal_notify the user if it "
                "matters, and schedule the next look; the user stops it by turning autopilot off.")
    open_steps = ctx.db.all("SELECT id, title FROM goals WHERE parent_id=? AND status!='done'", (goal["id"],))
    if open_steps:
        return "ERROR: steps still open: " + "; ".join(f"[{s['id']}] {s['title']}" for s in open_steps)
    now = ctx.db.clock.now()
    _mark_state(ctx, goal, status="done", run_state="done", completed=now, next_wake_at=None, blockers="")
    goal_log(ctx.db, goal["id"], "done", str(a.get("summary") or "Goal complete."), ctx.run_id, ctx.untrusted_seen)
    ctx.final_state = "done"
    return f"Goal #{goal['id']} is complete."


async def h_goal_notify(ctx, a):
    goal = _in_goal_run(ctx)
    if goal is None:
        return "ERROR: goal_notify only works while advancing a goal"
    day = ctx.db.clock.now() - 86400
    sent = ctx.db.one("SELECT COUNT(*) n FROM handoffs WHERE origin='goal' AND origin_id=? AND created>?",
                      (goal["id"], day))["n"]
    if sent >= GOAL_NOTIFY_PER_DAY:
        return (f"ERROR: this goal already told the user {sent} times in the last 24 hours. Put it in the progress "
                "log instead; the next notification can include it.")
    text = str(a["text"]).strip()
    # The user asked to be kept posted, so it's awaited news. Re-checked before it shows (and held in quiet hours);
    # labelled like a background task's result: private data, and outside content if the run read any.
    hid = handoff.submit(ctx.db, "goal", goal["id"], goal["title"], text, [f"goal:{goal['id']}", *ctx.refs],
                         kind="awaited", untrusted=bool(ctx.untrusted_seen), tainted=True)
    goal_log(ctx.db, goal["id"], "notified", text, ctx.run_id, ctx.untrusted_seen)
    ctx.progress = True
    status = await ctx.deliver(hid) if ctx.deliver else "pending"
    return {"delivered": "Sent to the user.", "waiting": "Queued: the user is in quiet hours; it goes out after.",
            "discarded": "Not sent: the re-check found it no longer holds."}.get(status, f"Queued ({status}).")


async def h_job_push(ctx, a):
    if _in_goal_run(ctx) is None:
        return "ERROR: job_push only works while advancing a goal; in a chat, just tell the user"
    return await career.push(ctx, a, h_goal_notify)


async def h_goal_autopilot(ctx, a):
    goal = ctx.db.get("goals", int(a["goal_id"]))
    if goal is None or goal["parent_id"] is not None:
        return f"ERROR: no top-level goal #{a['goal_id']}"
    on = bool(a.get("enabled", True))
    changes: dict[str, Any] = {"autopilot": int(on)}
    if a.get("budget_wakes") is not None:
        changes["budget_wakes"] = max(1, min(int(a["budget_wakes"]), 1000))
    if on and goal["status"] != "done":
        changes["run_state"] = "active"
        if not goal["next_wake_at"]:
            changes["next_wake_at"] = ctx.db.clock.now()
    ctx.db.update("goals", goal["id"], **changes)
    goal_log(ctx.db, goal["id"], "system", f"Autopilot {'on' if on else 'off'}", ctx.run_id, tainted=False)
    ctx.bus.publish("goals")
    budget = changes.get("budget_wakes", goal["budget_wakes"])
    return f"Autopilot {'on' if on else 'off'} for goal #{goal['id']}" + (f" (up to {budget} wake-ups)." if on else ".")


async def h_goal_subscribe(ctx, a):
    goal = ctx.db.get("goals", int(a["goal_id"]))
    if goal is None or goal["parent_id"] is not None:
        return f"ERROR: no top-level goal #{a['goal_id']}"
    if a.get("server"):  # one of the user's servers changed state (wisp/servers.py)
        name = str(a["server"]).strip()
        if name != "*" and not ctx.db.one("SELECT 1 FROM servers WHERE lower(name)=lower(?)", (name,)):
            return f"ERROR: no server named {name!r} (see server_list)"
        sid = add_subscription(ctx.db, "goal", goal["id"], name, None, a.get("debounce_minutes") or 1,
                               event="server.changed")
        ctx.bus.publish("goals")
        return (f"Subscription #{sid}: goal #{goal['id']} wakes when " + ("any server" if name == "*" else name)
                + " goes down, degrades or comes back" + ("" if goal["autopilot"] else " (once autopilot is on)") + ".")
    sid = add_subscription(ctx.db, "goal", goal["id"], a.get("sender"), a.get("keywords"), a.get("debounce_minutes"))
    ctx.bus.publish("goals")
    return (f"Subscription #{sid}: goal #{goal['id']} wakes when a matching email arrives"
            + ("" if goal["autopilot"] else " (once autopilot is on)") + ".")


def add_subscription(db: DB, owner_kind: str, owner_id: int, sender=None, keywords=None,
                     debounce_minutes=None, event: str = "mail.received") -> int:
    if isinstance(keywords, str):
        keywords = keywords.split(",")
    words = [str(k).strip().lower()[:60] for k in (keywords or []) if str(k).strip()][:10]
    minutes = max(1, min(int(debounce_minutes or 30), 1440))
    return db.insert("subscriptions", owner_kind=owner_kind, owner_id=owner_id, event=event,
                     match_sender=str(sender or "").strip().lower()[:200], match_keywords=",".join(words),
                     debounce_seconds=minutes * 60, created=db.clock.now())


def _mail_service(ctx):
    return getattr(ctx.db, "mail_service", None)


async def h_mail_mute(ctx, a):
    svc = _mail_service(ctx)
    if svc is None:
        return "ERROR: no mailbox service"
    field = next((f for f in ("sender", "domain", "subject", "keyword") if a.get(f)), None)
    if field is None:
        return "ERROR: give one of sender, domain, subject or keyword"
    rule = svc.add_mute(field, a[field])
    return f"Rule #{rule['id']}: emails matching {field} “{rule['value']}” won't notify the user any more."


async def h_mail_unmute(ctx, a):
    svc = _mail_service(ctx)
    return "Rule removed." if svc and svc.remove_mute(int(a["id"])) else f"No rule {a.get('id')}."


async def h_mail_mute_list(ctx, a):
    svc = _mail_service(ctx)
    rules = svc.mutes() if svc else []
    lines = [f"[{r['id']}] {r['field']} contains “{r['value']}”" for r in rules]
    return "\n".join(lines) or "No mute rules."


def _need_wake(a: dict) -> str | None:
    try:
        parse_when(a.get("when", ""), 0)
    except (ValueError, TypeError):
        return "when must look like '+2h', '+3d' or an ISO time like 2030-01-05T09:00"
    return None


def _need_text(field_name: str, limit: int = 2000) -> Callable[[dict], str | None]:
    def check(a: dict) -> str | None:
        v = a.get(field_name)
        ok = isinstance(v, str) and 0 < len(v.strip()) <= limit
        return None if ok else f"{field_name} must be 1-{limit} characters"
    return check


def build_tools() -> dict[str, Tool]:
    tools = [
        Tool('files_list', 'List user-approved folders without arguments, or list entries in one folder using its id. '
             'Paths are relative to that folder. Read-only; requires folder approval.',
             _obj({'folder': S, 'path': S}), h_files_list, _files_action('list'),
             reads_user_data=True, untrusted=True, check=_files_check('list')),
        Tool('files_read', 'Read a UTF-8 text file from a user-approved folder (id from files_list), up to 64 KiB. '
             'No writing or deleting. Paths are relative to the folder.', _obj({'folder': S, 'path': S}, ['folder', 'path']),
             h_files_read, _files_action('read'), reads_user_data=True, untrusted=True, check=_files_check('read')),
        Tool('files_search', 'Search literal text recursively in a user-approved folder. Skips binary files and links; '
             'bounded to 1000 entries, 1 MiB and 30 matches.',
             _obj({'folder': S, 'path': S, 'query': S}, ['folder', 'query']), h_files_search, _files_action('search'),
             reads_user_data=True, untrusted=True, check=_files_check('search')),
        Tool('doc_open', 'Open a long document (text, Markdown, .docx or .pdf, up to 50 MiB) from a user-approved '
             'folder so it can be searched and read in parts. Returns a doc number, page/character counts and its '
             'outline (headings with start offsets). Use this instead of files_read for anything over 64 KiB.',
             _obj({'folder': S, 'path': S}, ['folder', 'path']), h_doc_open, _doc_action('open'),
             reads_user_data=True, untrusted=True, check=_doc_check('open')),
        Tool('doc_search', 'Search an opened document for words or a phrase (literal match; spaces separate terms, '
             'spaces inside the document are ignored). Returns passages with start offsets, page and section; '
             'table-of-contents matches rank last. No match: try other wording or a shorter term.',
             _obj({'doc': I, 'query': S, 'limit': I}, ['doc', 'query']), h_doc_search, _doc_action('search'),
             reads_user_data=True, untrusted=True, check=_doc_check('search')),
        Tool('doc_read', 'Read part of an opened document from a character offset (from the outline or a search '
             'hit), default 4000 and at most 8000 characters. The reply says where the next part starts. To read a long '
             'section straight through, request its consecutive parts as several doc_read calls in one step.',
             _obj({'doc': I, 'start': I, 'chars': I}, ['doc']), h_doc_read, _doc_action('read'),
             reads_user_data=True, untrusted=True, check=_doc_check('read')),
        Tool("mail_list", "List emails (newest first).",
             _obj({"folder": {"type": "string", "enum": ["inbox", "sent"]}, "limit": I,
                   "unread_only": {"type": "boolean"}, "account": S}),
             h_mail_list, _act("mail", "list", "read"), reads_user_data=True, untrusted=True),
        Tool("mail_read", "Read one email by id. One-time codes and reset links are filtered out.",
             _obj({"id": I}, ["id"]), h_mail_read, _act("mail", "read", "read"), reads_user_data=True, untrusted=True),
        Tool("mail_send", "Send an email on the user's behalf.",
             _obj({"to": S, "subject": S, "body": S}, ["to", "body"]), h_mail_send,
             _act("mail", "send", "write", lambda a: str(a.get("to", "")).strip(),
                  lambda a: f"Send email to {a.get('to')}: “{a.get('subject', '')}”"), validate=_need_email),
        Tool("calendar_list", "List calendar events for the next N days.", _obj({"days": I}),
             h_calendar_list, _act("calendar", "list", "read"), reads_user_data=True),
        Tool("calendar_create", "Create a calendar event. start/end are ISO 'YYYY-MM-DDTHH:MM'.",
             _obj({"title": S, "start": S, "end": S, "location": S}, ["title", "start"]), h_calendar_create,
             _act("calendar", "create", "write", "",
                  lambda a: f"Add “{a.get('title')}” to your calendar at {a.get('start')}"), validate=_need_iso),
        Tool("weather", "Get a city's weather using Open-Meteo (no key). Returns 1..7 local dates starting today, "
             "with conditions, temperatures and rain probabilities. Prefer this to trying weather websites. "
             "For ambiguous names include the country or region; inspect the resolved location.",
             _obj({"city": S, "days": {"type": "integer", "minimum": 1, "maximum": 7}}, ["city"]),
             weather.lookup, None, untrusted=True, validate=weather.validate),
        Tool("market_quote", "Latest public quotes for A-share stocks, indexes, sector boards (e.g. '半导体') and funds, "
             "by name or code: price, change %, open/high/low, turnover, update time. Prefer this to finance websites. "
             "Ambiguous names list the other matches; pass a secid like '1.000001' to pick one.",
             _obj({"symbols": {"type": "array", "items": S, "minItems": 1, "maxItems": finance.MAX_SYMBOLS}},
                  ["symbols"]), finance.quote, None, untrusted=True, validate=finance.validate_quote),
        Tool("market_news", "The latest market news flashes (Sina Finance 7x24), optionally only those mentioning a "
             "keyword such as a company or sector. Each line has its time and link. Prefer this to news websites.",
             _obj({"keyword": S, "limit": {"type": "integer", "minimum": 1, "maximum": finance.MAX_NEWS}}),
             finance.news, None, untrusted=True, validate=finance.validate_news),
        Tool("market_kline", "K-line (candlestick) bars for one stock, index, board or US stock: date, open, close, "
             "high, low, change %, turnover, plus computed MA5/10/20, streak and volume vs its recent average. "
             "period: day | week | month | 60m | 30m | 15m | 5m; count 5..120. Prefer this to chart websites.",
             _obj({"symbol": S, "period": {"type": "string", "enum": list(finance.PERIODS)},
                   "count": {"type": "integer", "minimum": 5, "maximum": finance.MAX_BARS}}, ["symbol"]),
             finance.kline, None, untrusted=True, validate=finance.validate_kline),
        Tool("market_sentiment", "Today's A-share market mood in one page: advancers vs decliners and turnover, "
             "limit-up / broken-limit-up / limit-down counts and broken rate, the tallest limit-up streaks, the themes "
             "limit-ups rode (Tonghuashun), leading and lagging boards, and Tonghuashun's hot-stock list with the "
             "reason each is hot. Use it for 'how is the market today' or before explaining a sector move.",
             _obj({}), finance.sentiment, None, untrusted=True),
        Tool("market_explain", "Material for 'why did this stock jump or fall': its quote, the last 20 days "
             "(streak, volume vs average), five days of main-force fund flow, today's limit-up details if any "
             "(streak, first seal time, breaks, industry), Tonghuashun's hot-list reason, and news flashes naming it. "
             "Facts only: draw the conclusion yourself, say which facts support it and how sure you are.",
             _obj({"symbol": S}, ["symbol"]), finance.explain, None, untrusted=True, validate=finance.validate_symbol),
        Tool("tech_news", "Latest tech news from public feeds, newest first: region cn (IT之家), global (TechCrunch, "
             "The Verge, Ars Technica) or all; optionally only items mentioning a keyword (e.g. 'AI', '芯片', "
             "'Nvidia'). Each line has time, source, title and link. Prefer this to news websites.",
             _obj({"region": {"type": "string", "enum": ["cn", "global", "all"]}, "keyword": S,
                   "limit": {"type": "integer", "minimum": 1, "maximum": technews.MAX_ITEMS}}),
             technews.tech_news, None, untrusted=True, validate=technews.validate),
        Tool("job_save", "Save a job posting to the user's job pool (their own job search). Deduped on company + title "
             "+ city: a repeat adds the link as another source and reports a changed JD. url: the posting's own page, "
             "not the list it was found on (web_fetch or browser_read links=true gives each posting's link; Boss "
             "must use https://www.zhipin.com/job_detail/<id>.html); jd: the "
             "posting's duties and requirements as written (if the page says it's taken down, include that: the job "
             "is closed); fit: one line on how it matches the user. Never applies for anything.",
             _obj({"company": S, "title": S, "city": S, "url": S, "jd": S, "source": S, "fit": S},
                  ["company", "title"]), career.save,
             _act("self", "job_save", "write", "jobs", lambda a: f"Save the job {a.get('company')} · {a.get('title')}"),
             validate=career.validate_save),
        Tool("job_list", "List saved jobs. status: one of new, interested, applied, interview, offer, declined, "
             "rejected, closed, or 'open' for all still in play; unpushed=true for jobs not yet sent to the user. "
             "Also lists the user's reasons for jobs they turned down: use them when judging fit.",
             _obj({"status": S, "unpushed": {"type": "boolean"}, "query": S, "limit": I}), career.list_jobs,
             None, untrusted=True),
        Tool("job_detail", "One saved job in full: company, title, link, status, the user's notes and the JD as "
             "saved. Use it before writing a greeting for that job or comparing it with the user's resume.",
             _obj({"id": I}, ["id"]), career.detail, None, untrusted=True, validate=career.validate_detail),
        Tool("job_check", "Re-open saved postings (ids, or else the open ones checked longest ago, up to 8) to see "
             "whether they were taken down or their JD changed; records what it finds.",
             _obj({"ids": {"type": "array", "items": I, "minItems": 1, "maxItems": 20}}), career.check, None, untrusted=True),
        Tool("job_update", "Record the user's own decision on jobs: status (interested, applied, interview, offer, "
             "declined, rejected, closed), the reason when they turn one down, or notes. Only on the user's word.",
             _obj({"ids": {"type": "array", "items": I, "minItems": 1, "maxItems": 20}, "status": S, "reason": S, "notes": S}, ["ids"]), career.update,
             _act("self", "job_update", "write", "jobs",
                  lambda a: f"Mark job(s) {', '.join(f'#{i}' for i in a.get('ids') or [])}"
                            + (f" {a['status']}" if a.get("status") else "")
                            + (f" ({a['reason']})" if a.get("reason") else "")),
             validate=career.validate_update),
        Tool("server_list", "The user's servers (only the user adds them): state, what is checked, the last look.",
             _obj({}), servers.h_list, _act("servers", "list", "read", "servers", "List your servers")),
        Tool("server_check", "Check the user's servers now (name, or all): HTTP status and latency, certificate, "
             "and over ssh load, memory, disk and the listed services; with break-in watch on, also signs of an intrusion "
             "against the user's accepted baseline (SECURITY: lines; state 'alert' until the user accepts them). Fixed "
             "read-only checks. Report SECURITY findings plainly to the user; you can't clear them, only the user can.",
             _obj({"name": S}), servers.h_check,
             _act("servers", "check", "read", lambda a: a.get("name") or "all", "Check your servers"),
             validate=servers.validate_name),
        Tool("server_history", "A server's state changes and latest check over the last hours (default 24).",
             _obj({"name": S, "hours": I}, ["name"]), servers.h_history,
             _act("servers", "history", "read", lambda a: a.get("name", ""), "Read a server's check history"),
             validate=servers.validate_name),
        Tool("server_restart", "Restart one of the services the user listed for a server (always needs their OK). "
             "If it reports UNKNOWN, run server_check before trying again.",
             _obj({"name": S, "service": S}, ["name", "service"]), servers.h_restart,
             _act("servers", "restart", "write", lambda a: f"{a.get('name')}/{a.get('service')}",
                  lambda a: f"Restart {a.get('service')} on {a.get('name')}"),
             validate=servers.validate_name),
        Tool("browser_read", "Read-only background Chrome for websites the USER added on Connections. Only use "
             "when web_fetch cannot read a page because it needs JavaScript or login. Opens and reads pages, with "
             "limited scrolling; no clicks, typing, applications or HR messages. On login/verification, stop and "
             "tell the user to handle it in the visible window; never solve or bypass verification. links=true "
             "returns text: URL links; use a posting's /job_detail/<id>.html link for Boss job_save.",
             _obj({"url": S, "links": {"type": "boolean"}}, ["url"]), browser.h_read,
             _act("browser", "read", "read", lambda a: a.get("url", ""), "Read a page in background Chrome"),
             reads_user_data=True, untrusted=True, validate=_need_safe_url),
        Tool("web_fetch", "Fetch a web page or call a web API. Use surrogate tokens from secret_list in headers. "
             "Pages are cut at 6000 characters; the cut says which start to pass to read on. The page text has no "
             "link targets: links=true returns the page's links instead (text: URL), to open one.",
             _obj({"url": S, "method": S, "headers": {"type": "object"}, "body": S,
                   "start": {"type": "integer", "minimum": 0}, "links": {"type": "boolean"}}, ["url"]), h_web_fetch,
             None, untrusted=True, validate=_need_safe_url),
        Tool("shop_search", "Search products in connected stores.", _obj({"query": S}, ["query"]),
             h_shop_search, _act("shop", "search", "read")),
        Tool("shop_buy", "Buy a product (always needs the user's approval; pays with a single-use card).",
             _obj({"item_id": S, "qty": I}, ["item_id"]), h_shop_buy,
             _act("shop", "buy", "purchase",
                  lambda a: (C.shop_item(a.get("item_id", "")) or {}).get("merchant", "?"), _buy_purpose),
             validate=_need_item),
        Tool("file_write", "Write a text file in your workspace (files/).", _obj({"path": S, "content": S},
             ["path", "content"]), h_file_write,
             _act("self", "file_write", "write", lambda a: str(a.get("path", "")),
                  lambda a: f"Save the file files/{a.get('path')}"),
             write_path=lambda ctx, a: _safe_file(ctx, a["path"])),
        Tool("file_read", "Read a text file from your workspace (8000 characters at a time; pass start to read on).",
             _obj({"path": S, "start": {"type": "integer", "minimum": 0}}, ["path"]), h_file_read,
             reads_user_data=True),
        Tool("file_list", "List files in your workspace.", _obj({}), h_file_list),
        Tool("image_read", "Look at an image in your workspace (one the user attached in chat, under uploads/): the "
             "vision model answers a question about it. mode=ocr transcribes all its text word for word (use it for "
             "resumes, job posts, screenshots of text); region=left,top,right,bottom in percent zooms into one part "
             "(e.g. 0,70,50,100 for the bottom-left) when something is small. Long screenshots are read in pieces "
             "automatically. For documents use file_read on the .txt.",
             _obj({"path": S, "question": S, "mode": {"type": "string", "enum": ["describe", "ocr"]}, "region": S},
                  ["path"]), h_image_read, reads_user_data=True),
        Tool("memory_read", "Read a memory file (user.md holds facts about the user).", _obj({"file": S}),
             h_memory_read, reads_user_data=True),
        Tool("memory_write", "Remember something that stays true about the user (append) or rewrite a memory file. "
             "Not for decisions about one current thing (pause this, not now): those live in the task or reminder.",
             _obj({"file": S, "content": S,
                   "replaces": {"type": "array", "items": S, "description": "ids (m12) this new fact updates"},
                   "kind": {"type": "string", "enum": ["profile", "preference", "fact", "episode"]},
                   "mode": {"type": "string", "enum": ["append", "replace"],
                            "description": "replace rewrites a whole file other than user.md"},
                   "keys": {"type": "array", "items": S,
                            "description": "3-8 other words someone might use when asking about this later: the "
                                           "category, synonyms, the English word (for 周末去西湖边跑步: 运动 锻炼 "
                                           "健身 exercise). Only used to find the memory, never shown."}},
                  ["content"]),
             h_memory_write,
             _act("self", "memory_write", "write", lambda a: str(a.get("file", "user.md")),
                  lambda a: f"{'Rewrite' if a.get('mode') == 'replace' else 'Add to'} memory file "
                            f"{a.get('file', 'user.md')}: “{str(a.get('content', ''))[:120]}”"
                            + (f" (replacing {', '.join(map(str, a['replaces']))})" if a.get("replaces") else "")),
             validate=_need_memory_name, write_path=lambda ctx, a: ctx.memory_dir / a.get("file", "user.md")),
        Tool("memory_search", "Search the user's long-term memories and earlier conversations (e.g. what they said "
             "about a trip last month). Use it when the memories shown with a request don't cover what you need; "
             "search in your own words too (the category, synonyms) if the first try finds nothing.",
             _obj({"query": S}, ["query"]), h_memory_search, reads_user_data=True),
        Tool("memory_forget", "Forget what the user asks you to forget (e.g. 钢琴课): deletes every memory that "
             "mentions it, for good, and keeps it from being saved again.", _obj({"query": S}, ["query"]),
             h_memory_forget,
             _act("self", "memory_forget", "write", lambda a: "user.md",
                  lambda a: f"Forget memories about “{str(a.get('query', ''))[:60]}”")),
        Tool("artifact_create", "Create a rich, interactive artifact (a complete HTML page) and share it.",
             _obj({"title": S, "content": S, "kind": {"type": "string", "enum": ["html", "markdown"]}},
                  ["title", "content"]), h_artifact_create,
             _act("self", "artifact_create", "write", lambda a: str(a.get("title", "")),
                  lambda a: f"Create the artifact “{a.get('title')}”")),
        Tool("artifact_update", "Replace an artifact's content.", _obj({"id": I, "content": S}, ["id", "content"]),
             h_artifact_update,
             _act("self", "artifact_update", "write", lambda a: f"artifact:{a.get('id')}",
                  lambda a: f"Replace the content of artifact #{a.get('id')}")),
        Tool("web_search", "Search the web (Bing). Returns titles, links and snippets; open a result with web_fetch. "
             "Use it to look up facts, compare options, or check the pros and cons of an approach.",
             _obj({"query": S, "limit": {"type": "integer", "minimum": 1, "maximum": 10}}, ["query"]), h_web_search,
             untrusted=True),
        Tool("plan_update", "Mark progress on the plan for this request (shown as 'Plan for this request'): step "
             "number, status done | failed | skipped (or doing), and a short note. A failed step makes the plan "
             "get revised.",
             _obj({"step": I, "status": {"type": "string", "enum": ["doing", "done", "failed", "skipped"]},
                   "note": S}, ["step", "status"]), h_plan_update),
        Tool("tool_search", "Load tools listed under 'More tools' so you can call them: query \"select:name1,name2\" "
             "for exact names, or English keywords to find matching tools. Returns their descriptions and parameters.",
             _obj({"query": S}, ["query"]), _h_tool_search),
        Tool("todo_list", "List the user's to-dos (shown on their desktop board).",
             _obj({"include_done": {"type": "boolean"}}), h_todo_list, reads_user_data=True),
        Tool("workflow_create", "Split a request into steps that run in parallel in the background (a DAG). nodes: "
             "[{id, task, depends_on?: [ids], resources?: ['desktop' | 'file:<path>']}], at most 12. Each task must be "
             "self-contained: the step sees only its task and the results of the steps it depends on. Use a final step "
             "that depends on the others to combine their results. Steps that use the mouse/keyboard need "
             "resources ['desktop'] (they never run at the same time).",
             _obj({"title": S, "nodes": {"type": "array", "items": _obj(
                 {"id": S, "task": S, "depends_on": {"type": "array", "items": S},
                  "resources": {"type": "array", "items": S}}, ["id", "task"])},
                   "budget_tokens": I}, ["title", "nodes"]), h_workflow_create,
             _act("self", "workflow_create", "write", lambda a: f"workflow:{str(a.get('title', ''))[:80]}",
                  lambda a: f"Start the workflow “{str(a.get('title', ''))[:80]}” with "
                            f"{len(a.get('nodes') or [])} steps: "
                            + "; ".join(f"{n.get('id')}: {str(n.get('task', ''))[:80]}"
                                        for n in (a.get("nodes") or [])[:12] if isinstance(n, dict))),
             validate=_wf_nodes_problem),
        Tool("workflow_status", "Status of a workflow and each of its steps.", _obj({"id": I}, ["id"]),
             h_workflow_status),
        Tool("workflow_wait", "Wait (up to timeout seconds, max 120) for a workflow to finish; returns its status and "
             "the results of its final steps.", _obj({"id": I, "timeout": I}, ["id"]), h_workflow_wait),
        Tool("workflow_result", "The result of one step of a workflow.", _obj({"id": I, "node": S}, ["id", "node"]),
             h_workflow_result),
        Tool("workflow_cancel", "Cancel a workflow: running steps stop and the rest don't start.",
             _obj({"id": I}, ["id"]), h_workflow_cancel,
             _act("self", "workflow_cancel", "write", lambda a: f"workflow:{a.get('id')}",
                  lambda a: f"Cancel workflow #{a.get('id')}")),
        Tool("remind", "Reminder: at `when` the user gets exactly `text` (short, in their words, e.g. '站起来喝杯水'). "
             "One-time: when is '+10m', '2h', '18:30', 'tomorrow 8:00' or 'YYYY-MM-DD HH:MM' (user's time zone); "
             "several comma-separated times make one reminder each. Repeating at fixed times: set repeat to "
             "'daily', 'weekdays' (Mon-Fri), 'workdays' (China's official workdays: skips public holidays, includes "
             "make-up weekends), 'trading days' (A-share: skips holidays and weekends), 'weekends' or days like "
             "'mon,thu', and when to the clock times, e.g. "
             "'9:20, 10:30, 13:30'. It repeats until cancelled: one call, never a batch of one-time reminders.",
             _obj({"text": S, "when": S, "repeat": S}, ["text", "when"]), h_remind,
             _act("self", "remind", "write", "reminders", _remind_title),
             validate=_need_reminder),
        Tool("reminder_list", "List the reminders still to come (one-time and repeating).", _obj({}), h_reminder_list),
        Tool("reminder_cancel", "Cancel reminders: id, or ids for several at once.",
             _obj({"id": I, "ids": {"type": "array", "items": I}}), h_reminder_cancel,
             _act("self", "reminder_cancel", "write", lambda a: "reminder:" + ",".join(map(str, _reminder_ids(a))),
                  lambda a: f"Cancel reminder #{', #'.join(map(str, _reminder_ids(a)))}"),
             validate=_need_reminder_ids),
        Tool("todo_add", "Add a to-do for the user (appears on their desktop board). due: optional YYYY-MM-DD.",
             _obj({"text": S, "due": S}, ["text"]), h_todo_add,
             _act("self", "todo_add", "write", "todos",
                  lambda a: f"Add a to-do: “{str(a.get('text', ''))[:120]}”" + (f" (due {a.get('due')})" if a.get("due") else ""))),
        Tool("todo_done", "Mark one of the user's to-dos done (or done=false to reopen it).",
             _obj({"id": I, "done": {"type": "boolean"}}, ["id"]), h_todo_done,
             _act("self", "todo_done", "write", lambda a: f"todo:{a.get('id')}",
                  lambda a: f"Mark to-do #{a.get('id')} {'open' if a.get('done') is False else 'done'}")),
        Tool("proactive_prefs", "Record what the user does / doesn't want you to bring up on your own (e.g. 'no weather "
             "updates'), or turn looking back over finished chats on/off.",
             _obj({"likes": S, "dislikes": S, "mode": {"type": "string", "enum": ["append", "replace"]},
                   "lookback": {"type": "boolean"}}), h_proactive_prefs,
             _act("self", "proactive_prefs", "write", "proactive",
                  lambda a: "Update what I bring up on my own: "
                            + "; ".join(f"{k}: {a[k]}" for k in ("likes", "dislikes", "lookback") if a.get(k) is not None))),
        Tool("screen_look", "Look at the user's screen: takes a screenshot (the user must approve each time) and "
             "answers a question about what is visible. Use when the user asks about something on their screen.",
             _obj({"question": S}), h_screen_look,
             _act("screen", "capture", "read", "screen",
                  lambda a: f"Take a screenshot and look at: {str(a.get('question') or 'your screen')[:150]}"),
             reads_user_data=True, untrusted=True),
        Tool("computer_look", "Look at the user's computer before operating it: a screenshot answered by the vision "
             "model (the user must approve) plus a numbered list of the foreground window's buttons, fields and menu "
             "items with screen coordinates. Use the numbers as element in computer_act.",
             _obj({"question": S}), h_computer_look,
             computer_look_action,
             reads_user_data=True, untrusted=True),
        Tool('computer_browse', 'Only after browser_read fails: ask once to use the foreground Edge/Chrome window '
             'for this task, for 20 minutes. The user must have the requested site open there. Approval covers '
             'window-only screenshots, scrolling, safe links and job search fields. Never contact HR, send or apply. '
             'Respect background-first requests; never retry declined foreground permission in this task.',
             _obj({'url': S}, ['url']), h_computer_browse, foreground_action, reads_user_data=True, untrusted=True,
             validate=_need_safe_url),
        Tool("computer_act", "Operate the user's computer, one step at a time (each step needs the user's OK): "
             "click / double_click / right_click an element (id from computer_look; x,y only as a fallback), "
             "type text (into the element, or into the window from the latest look), key (e.g. enter, ctrl+s, "
             "alt+tab), scroll (amount, positive = up; over the element, or the window's middle) or open_app (a plain "
             "program name like notepad). Every step except open_app goes to the window the latest look listed. "
             "Returns the refreshed control list; check it before the next step.",
             _obj({"action": {"type": "string", "enum": list(COMPUTER_ACTIONS)}, "element": I, "x": I, "y": I,
                   "text": S, "keys": S, "app": S, "amount": I}, ["action"]),
             h_computer_act, computer_action, reads_user_data=True, untrusted=True, check=_computer_check),
        Tool("avatar_get", "Your own avatar: the active one and recent candidates; with id, that avatar's SVG source.",
             _obj({"id": I}), h_avatar_get),
        Tool("avatar_create", "Draw a new avatar for yourself as a square SVG (basic shapes and gradients only; "
             "no text, images or scripts). It becomes a candidate the user sees; it does not replace the current one.",
             _obj({"prompt": S, "svg": S}, ["prompt", "svg"]), h_avatar_create,
             _act("self", "avatar_create", "write", "avatars", lambda a: f"Draw an avatar candidate: {a.get('prompt')}")),
        Tool("avatar_edit", "Make a changed version of an existing avatar (read it with avatar_get id first). "
             "The result is a new candidate.",
             _obj({"id": I, "prompt": S, "svg": S}, ["id", "prompt", "svg"]), h_avatar_edit,
             _act("self", "avatar_edit", "write", "avatars", lambda a: f"Edit avatar #{a.get('id')}: {a.get('prompt')}")),
        Tool("avatar_set", "Make a candidate your active avatar (only when the user asked to switch).",
             _obj({"id": I}, ["id"]), h_avatar_set,
             _act("self", "avatar_set", "write", "avatar", lambda a: f"Change your avatar to #{a.get('id')}")),
        Tool("goal_create", "Create a goal with an action plan (steps become sub-goals). ongoing=true for a watch "
                            "that never ends (\"keep an eye on X and tell me when something important happens\"): "
                            "it has no completion and a weekly wake-up budget.",
             _obj({"title": S, "steps": {"type": "array", "items": S}, "category": S, "notes": S, "parent_id": I,
                   "ongoing": {"type": "boolean"}}, ["title"]), h_goal_create,
             # Steps are what an autopilot run later works on: after outside content, creating them needs an OK.
             _goal_act("goal_create", lambda a: f"Create the goal “{str(a.get('title'))[:GOAL_TITLE_MAX]}”"
                       + (f" with steps: {'; '.join(str(x)[:GOAL_TITLE_MAX] for x in (a.get('steps') or [])[:GOAL_STEPS_MAX])}"
                          if a.get("steps") else "")
                       + (f". Notes: {str(a['notes'])[:GOAL_NOTES_MAX]}" if a.get("notes") else "")
                       + (" (ongoing watch)" if a.get("ongoing") else ""),
                       target=lambda ctx, a: f"goal:{a['parent_id']}" if a.get("parent_id") else "goal:new")),
        Tool("goal_update", "Rename, annotate or complete/reactivate a goal or step.",
             _obj({"id": I, "title": S, "status": {"type": "string", "enum": ["active", "done"]}, "notes": S},
                  ["id"]), h_goal_update,
             _goal_act("goal_update", lambda a: f"Change goal #{a.get('id')}: " + "; ".join(
                       f"{k} → {str(a[k])[:GOAL_NOTES_MAX if k == 'notes' else GOAL_TITLE_MAX]}"
                       for k in ("title", "status", "notes") if k in a),
                       target=lambda ctx, a: f"goal:{a.get('id')}")),
        Tool("goal_autopilot", "Turn autopilot on or off for a top-level goal: with it on, you work on the goal "
                               "in the background across days, waking yourself up as needed.",
             _obj({"goal_id": I, "enabled": {"type": "boolean"}, "budget_wakes": I}, ["goal_id"]), h_goal_autopilot,
             _goal_act("goal_autopilot", lambda a: f"{'Start' if a.get('enabled', True) else 'Stop'} working on goal "
                       f"#{a.get('goal_id')} in the background"
                       + (f" (up to {a['budget_wakes']} wake-ups)" if a.get("budget_wakes") else ""),
                       target=lambda ctx, a: f"goal:{a.get('goal_id')}")),
        Tool("mail_mute", "Stop notifying the user about emails that match: sender, domain, subject or keyword "
                          "(give exactly one). Use when the user says certain mail needn't alert them.",
             _obj({"sender": S, "domain": S, "subject": S, "keyword": S}), h_mail_mute,
             _act("self", "mail_mute", "write", lambda a: "mail-mutes",
                  lambda a: "Stop notifications for emails where " + ", ".join(f"{k} contains “{v}”"
                                                                           for k, v in a.items() if v))),
        Tool("mail_unmute", "Remove an email mute rule by id.", _obj({"id": I}, ["id"]), h_mail_unmute,
             _act("self", "mail_unmute", "write", lambda a: "mail-mutes", lambda a: f"Remove mail mute rule #{a.get('id')}")),
        Tool("mail_mute_list", "List the email mute rules.", _obj({}), h_mail_mute_list),
        Tool("goal_subscribe", "Wake a top-level goal early when a matching email arrives (sender substring "
                               "and/or keywords; debounced), or with server='name' (or '*') when one of the user's "
                               "servers goes down, degrades or comes back.",
             _obj({"goal_id": I, "sender": S, "keywords": {"type": "array", "items": S}, "debounce_minutes": I,
                   "server": S}, ["goal_id"]), h_goal_subscribe,
             _goal_act("goal_subscribe", lambda a: (f"Wake goal #{a.get('goal_id')} when server {a['server']} "
                                                    "changes state") if a.get("server") else
                       f"Wake goal #{a.get('goal_id')} on new email"
                       + (f" from {a['sender']}" if a.get("sender") else "")
                       + (f" mentioning {', '.join(map(str, a['keywords']))}" if a.get("keywords") else ""),
                       target=lambda ctx, a: f"goal:{a.get('goal_id')}")),
        # Only meaningful while advancing a goal in the background (Goal Runner).
        Tool("goal_log_progress", "Record what you did or learned for the goal you are advancing. This log is "
                                  "your only memory between runs. Optionally set next_action.",
             _obj({"text": S, "next_action": S}, ["text"]), h_goal_log_progress,
             _goal_act("goal_log_progress", lambda a: f"Log goal progress: {str(a.get('text', ''))[:120]}"),
             validate=_need_text("text")),
        Tool("goal_step_done", "Mark one step of the goal you are advancing as done.",
             _obj({"step_id": I, "note": S}, ["step_id"]), h_goal_step_done,
             _goal_act("goal_step_done", lambda a: f"Mark step #{a.get('step_id')} done")),
        Tool("goal_schedule_wake", "Choose when to work on this goal next: '+30m', '+2h', '+3d' or an ISO time. "
                                   "Minimum gap 15 minutes.",
             _obj({"when": S, "reason": S}, ["when"]), h_goal_schedule_wake,
             _goal_act("goal_schedule_wake", lambda a: f"Wake up for this goal at {a.get('when')}"),
             validate=_need_wake),
        Tool("goal_mark_blocked", "Stop working on the goal because something outside your control blocks it.",
             _obj({"reason": S}, ["reason"]), h_goal_mark_blocked,
             _goal_act("goal_mark_blocked", lambda a: "Mark this goal blocked"), validate=_need_text("reason", 500)),
        Tool("goal_need_user", "Ask the user a question the goal can't progress without, then stop.",
             _obj({"question": S}, ["question"]), h_goal_need_user,
             _goal_act("goal_need_user", lambda a: "Ask the user about this goal"),
             validate=_need_text("question", 1000)),
        Tool("goal_notify", "Tell the user something important about the goal you are advancing, without pausing it "
                            "(at most 3 a day): what happened, why it matters, the source. Routine findings go in "
                            "goal_log_progress instead.",
             _obj({"text": S}, ["text"]), h_goal_notify,
             _goal_act("goal_notify", lambda a: f"Tell the user: {str(a.get('text', ''))[:120]}"),
             validate=_need_text("text", 2000)),
        Tool("job_push", "Tell the user about new matching jobs from the pool (ids from job_list unpushed=true) and "
                         "mark them sent, so no job reaches them twice. text: why these fit. Counts as a goal_notify.",
             _obj({"ids": {"type": "array", "items": I, "minItems": 1, "maxItems": 10}, "text": S},
                  ["ids", "text"]), h_job_push,
             _goal_act("job_push", lambda a: f"Send the user job(s) {', '.join(f'#{i}' for i in a.get('ids') or [])}"),
             validate=career.validate_push),
        Tool("goal_complete", "Finish the goal you are advancing (all steps must be done).",
             _obj({"summary": S}), h_goal_complete,
             _goal_act("goal_complete", lambda a: f"Mark this goal complete: {str(a.get('summary', ''))[:120]}")),
        Tool("goal_list", "List goals and their steps.", _obj({}), h_goal_list),
        Tool("task_schedule", "Schedule recurring background work that needs thinking, e.g. checking or summarising "
             "(a plain message at a time is remind). instruction is what to do each run. Either every_minutes, or "
             "at: clock times like '8:00' or '8:00, 18:00' with repeat 'daily' (default), 'weekdays', 'workdays' "
             "(China, skips public holidays), 'trading days' (A-share) or days like 'mon,thu'.",
             _obj({"title": S, "instruction": S, "every_minutes": I, "at": S, "repeat": S, "goal_id": I},
                  ["title", "instruction"]), h_task_schedule,
             _act("self", "task_schedule", "write", lambda a: str(a.get("title", "")),
                  lambda a: f"Schedule “{a.get('title')}” "
                            + (f"at {a.get('at')} ({a.get('repeat') or 'daily'})" if a.get("at")
                               else f"every {a.get('every_minutes')} min") + f": {a.get('instruction')}"),
             validate=_need_minutes),
        Tool("task_list", "List scheduled background tasks.", _obj({}), h_task_list),
        Tool("mcp_tools", "List what one of the user's connected systems (MCP servers, named in your instructions) "
             "can do: its tools, their arguments and which run freely.", _obj({"server": S}, ["server"]),
             h_mcp_tools, untrusted=True),
        Tool("skill_load", "Load one of the user's installed skills (listed in your instructions): its full "
             "instructions for this kind of task. Call it before doing a task the skill covers.",
             _obj({"name": S}, ["name"]), h_skill_load),
        Tool("skill_read", "Open a file a loaded skill refers to (for example references/templates.md).",
             _obj({"name": S, "path": S}, ["name", "path"]), h_skill_read),
        Tool("mcp_call", "Call a tool of one of the user's connected systems. arguments: an object matching that "
             "tool's arguments from mcp_tools. Results are data from that system.",
             _obj({"server": S, "tool": S, "arguments": {"type": "object"}}, ["server", "tool"]), h_mcp_call,
             _mcp_action, reads_user_data=True, untrusted=True, validate=_need_mcp, check=_check_mcp_args),
        Tool("task_cancel", "Cancel a background task.", _obj({"id": I}, ["id"]), h_task_cancel,
             _act("self", "task_cancel", "write", lambda a: f"task:{a.get('id')}",
                  lambda a: f"Cancel background task #{a.get('id')}")),
        Tool("space_create", "Create a space: a named group of chats with standing instructions the agent "
                             "follows in every chat inside it. Use when the user wants a space about a topic.",
             _obj({"name": S, "instructions": S}, ["name"]), h_space_create,
             _act("self", "space_create", "write", lambda a: f"space:{a.get('name')}",
                  lambda a: f"Create the space “{a.get('name')}” with instructions: {a.get('instructions') or '(none)'}"),
             validate=_need_space),
        Tool("idea_add", "Suggest an idea to the user in the Ideas tab.",
             _obj({"title": S, "body": S, "prompt": S, "goal_id": I}, ["title"]), h_idea_add),
        Tool("ask_options", "Ask the user a multiple-choice question, then stop and wait.",
             _obj({"question": S, "options": {"type": "array", "items": S}}, ["question", "options"]), h_ask_options),
        Tool("secret_list", "List stored credentials as surrogate tokens (you never see real values).",
             _obj({}), h_secret_list),
    ]
    return {t.name: t for t in tools}


def web_action(ctx: RunContext, a: dict) -> Action:
    url = str(a.get("url", ""))
    method = str(a.get("method", "GET")).upper()
    creds = ctx.sentinel.referenced_secrets(url, json.dumps(a.get("headers") or {}), str(a.get("body") or ""))
    return Action("web", "fetch", "egress", target=url,
                  purpose=f"{method} {url}" + (f" (with your credential {', '.join(creds)})" if creds else ""),
                  params={"url": url, "method": method, "headers": a.get("headers") or {},
                          "body": a.get("body")}, tainted=ctx.tainted, run_id=ctx.run_id,
                  task_id=ctx.task_id, http_method=method, credentials=creds, untrusted_seen=ctx.untrusted_seen,
                  goal_id=ctx.goal_id)


TOOLS = build_tools()
TOOLS["web_fetch"].action = web_action
TOOLS["web_search"].action = search_action


def describe_args(a: dict) -> str:
    s = json.dumps(a, ensure_ascii=False)
    return s if len(s) < 160 else s[:157] + "…"
