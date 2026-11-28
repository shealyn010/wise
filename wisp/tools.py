"""Tools the agent can call. Each tool declares the Sentinel Action it needs (if any)."""
from __future__ import annotations

import json
import re
from datetime import datetime
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import urlparse

from . import connectors as C
from .db import DB
from .events import EventBus
from .guard import filter_sensitive_email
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
    post: Callable[..., Any] | None = None  # agent.post_message bound to this run
    asked_user: bool = False
    has_new_message: Callable[[], bool] | None = None  # set by interactive runs
    notes: list[str] = field(default_factory=list)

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
                      untrusted_seen=ctx.untrusted_seen)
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
    return None if MEMORY_NAME.match(str(a.get("file", "user.md"))) else "invalid memory file name (use e.g. notes.md)"


def _need_safe_url(a: dict) -> str | None:
    url = str(a.get("url", ""))
    if SURROGATE_RE.search(urlparse(url).netloc):
        return "credentials may only go in the path, query, headers or body — not the host or port"
    return None


def _need_minutes(a: dict) -> str | None:
    try:
        return None if 1 <= int(a.get("every_minutes")) <= 525600 else "every_minutes must be 1..525600"
    except (TypeError, ValueError):
        return "every_minutes must be a whole number"


# -- handlers -------------------------------------------------------------------------
async def h_mail_list(ctx, a):
    rows = C.mail_list(ctx.db, a.get("folder", "inbox"), a.get("limit", 10), bool(a.get("unread_only")))
    if not rows:
        return "No messages."
    return "\n".join(f"[{r['id']}] {'(unread) ' if r['unread'] else ''}{r['sender']} — "
                     f"{filter_sensitive_email(r['subject'])[0]}" for r in rows)


async def h_mail_read(ctx, a):
    row = C.mail_read(ctx.db, a["id"])
    if not row:
        return f"No message with id {a['id']}."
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
    out = await C.web_fetch(url, headers=headers, method=str(a.get("method", "GET")).upper(), body=body)
    # Never hand real credentials back to the model, even if the site echoes them.
    return ctx.sentinel.redact_secrets(out.replace(url, a["url"]))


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
    return p.read_text(encoding="utf-8")[:8000]


async def h_file_list(ctx, a):
    base = ctx.files_dir
    files = sorted(str(p.relative_to(base)).replace("\\", "/") for p in base.rglob("*") if p.is_file())
    return "\n".join(files) or "(no files)"


async def h_memory_read(ctx, a):
    name = a.get("file", "user.md")
    if not MEMORY_NAME.match(name):
        return "Invalid memory file name."
    p = ctx.memory_dir / name
    return p.read_text(encoding="utf-8") if p.exists() else f"(memory file {name} is empty)"


async def h_memory_write(ctx, a):
    name = a.get("file", "user.md")
    if not MEMORY_NAME.match(name):
        return "Invalid memory file name (use lowercase like notes.md)."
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
                parent_id: int | None = None, notes: str = "") -> int:
    pos = (db.one("SELECT COALESCE(MAX(position), -1) + 1 AS p FROM goals WHERE parent_id IS ?", (parent_id,)) or {"p": 0})["p"]
    gid = db.insert("goals", parent_id=parent_id, title=title, notes=notes, category=category,
                    position=pos, created=db.clock.now())
    for i, s in enumerate(steps or []):
        db.insert("goals", parent_id=gid, title=s, category=category, position=i, created=db.clock.now())
    return gid


async def h_goal_create(ctx, a):
    gid = create_goal(ctx.db, a["title"], a.get("steps") or [], a.get("category", "Personal"),
                      a.get("parent_id"), a.get("notes", ""))
    ctx.db.log("goal", f"Created goal “{a['title']}” with {len(a.get('steps') or [])} steps", ctx.run_id, goal_id=gid)
    ctx.bus.publish("goals")
    return f"Goal #{gid} created."


async def h_goal_update(ctx, a):
    row = ctx.db.get("goals", int(a["id"]))
    if not row:
        return f"No goal {a['id']}."
    changes = {}
    if a.get("title"):
        changes["title"] = a["title"]
    if a.get("status") in ("active", "done"):
        changes["status"] = a["status"]
        changes["completed"] = ctx.db.clock.now() if a["status"] == "done" else None
    if a.get("notes") is not None:
        changes["notes"] = a["notes"]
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


def create_task(db: DB, title: str, instruction: str, every_minutes: int, goal_id: int | None = None,
                first_run_in: float | None = None) -> int:
    every = max(1, int(every_minutes))
    return db.insert("tasks", goal_id=goal_id, title=title, instruction=instruction, interval_minutes=every,
                     next_run=db.clock.now() + (every * 60 if first_run_in is None else first_run_in),
                     created=db.clock.now())


async def h_task_schedule(ctx, a):
    tid = create_task(ctx.db, a["title"], a["instruction"], a["every_minutes"], a.get("goal_id"))
    ctx.db.log("task", f"Scheduled “{a['title']}” every {a['every_minutes']} min", ctx.run_id, task_id=tid)
    ctx.bus.publish("tasks")
    return f"Background task #{tid} scheduled every {a['every_minutes']} minutes."


async def h_task_list(ctx, a):
    rows = ctx.db.all("SELECT * FROM tasks ORDER BY next_run")
    return "\n".join(f"[{t['id']}] {t['title']} — every {t['interval_minutes']} min"
                     f"{'' if t['enabled'] else ' (paused)'}" for t in rows) or "No background tasks."


async def h_task_cancel(ctx, a):
    ctx.db.execute("DELETE FROM tasks WHERE id=?", (int(a["id"]),))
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


def build_tools() -> dict[str, Tool]:
    tools = [
        Tool("mail_list", "List emails (newest first).",
             _obj({"folder": {"type": "string", "enum": ["inbox", "sent"]}, "limit": I,
                   "unread_only": {"type": "boolean"}}),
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
        Tool("web_fetch", "Fetch a web page or call a web API. Use surrogate tokens from secret_list in headers.",
             _obj({"url": S, "method": S, "headers": {"type": "object"}, "body": S}, ["url"]), h_web_fetch,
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
                  lambda a: f"Save the file files/{a.get('path')}")),
        Tool("file_read", "Read a text file from your workspace.", _obj({"path": S}, ["path"]), h_file_read,
             reads_user_data=True),
        Tool("file_list", "List files in your workspace.", _obj({}), h_file_list),
        Tool("memory_read", "Read a memory file (user.md holds facts about the user).", _obj({"file": S}),
             h_memory_read, reads_user_data=True),
        Tool("memory_write", "Remember something durable about the user (append) or rewrite a memory file.",
             _obj({"file": S, "content": S, "mode": {"type": "string", "enum": ["append", "replace"]}}, ["content"]),
             h_memory_write,
             _act("self", "memory_write", "write", lambda a: str(a.get("file", "user.md")),
                  lambda a: f"{'Rewrite' if a.get('mode') == 'replace' else 'Add to'} memory file "
                            f"{a.get('file', 'user.md')}: “{str(a.get('content', ''))[:120]}”"),
             validate=_need_memory_name),
        Tool("artifact_create", "Create a rich, interactive artifact (a complete HTML page) and share it.",
             _obj({"title": S, "content": S, "kind": {"type": "string", "enum": ["html", "markdown"]}},
                  ["title", "content"]), h_artifact_create,
             _act("self", "artifact_create", "write", lambda a: str(a.get("title", "")),
                  lambda a: f"Create the artifact “{a.get('title')}”")),
        Tool("artifact_update", "Replace an artifact's content.", _obj({"id": I, "content": S}, ["id", "content"]),
             h_artifact_update,
             _act("self", "artifact_update", "write", lambda a: f"artifact:{a.get('id')}",
                  lambda a: f"Replace the content of artifact #{a.get('id')}")),
        Tool("goal_create", "Create a goal with an action plan (steps become sub-goals).",
             _obj({"title": S, "steps": {"type": "array", "items": S}, "category": S, "notes": S, "parent_id": I},
                  ["title"]), h_goal_create),
        Tool("goal_update", "Rename, annotate or complete/reactivate a goal or step.",
             _obj({"id": I, "title": S, "status": {"type": "string", "enum": ["active", "done"]}, "notes": S},
                  ["id"]), h_goal_update),
        Tool("goal_list", "List goals and their steps.", _obj({}), h_goal_list),
        Tool("task_schedule", "Schedule recurring background work. instruction is what to do each run.",
             _obj({"title": S, "instruction": S, "every_minutes": I, "goal_id": I},
                  ["title", "instruction", "every_minutes"]), h_task_schedule,
             _act("self", "task_schedule", "write", lambda a: str(a.get("title", "")),
                  lambda a: f"Schedule “{a.get('title')}” every {a.get('every_minutes')} min: {a.get('instruction')}"),
             validate=_need_minutes),
        Tool("task_list", "List scheduled background tasks.", _obj({}), h_task_list),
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
                  task_id=ctx.task_id, http_method=method, credentials=creds, untrusted_seen=ctx.untrusted_seen)


TOOLS = build_tools()
TOOLS["web_fetch"].action = web_action


def describe_args(a: dict) -> str:
    s = json.dumps(a, ensure_ascii=False)
    return s if len(s) < 160 else s[:157] + "…"
