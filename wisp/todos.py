"""To-dos and the desktop board: the user's to-dos, each goal's next step, what waits for approval, today's events.

To-dos are added by the user (widget / Settings) or by the agent's todo_add tool, which is an ordinary self write
through the Sentinel (it asks once after the conversation read outside content). A to-do the agent wrote after
outside content is marked untrusted and wrapped when read back into a prompt.
"""
from __future__ import annotations

import re
from datetime import date

from .guard import wrap_untrusted

DUE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
TEXT_MAX = 300
OPEN_MAX = 200


def clean_text(text) -> str:
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    if not 1 <= len(text) <= TEXT_MAX:
        raise ValueError(f"a to-do needs 1-{TEXT_MAX} characters")
    return text


def clean_due(due) -> str:
    due = str(due or "").strip()
    if due and (not DUE.match(due) or not _valid(due)):
        raise ValueError("due must be a date like 2026-12-01")
    return due


def _valid(d: str) -> bool:
    try:
        date.fromisoformat(d)
        return True
    except ValueError:
        return False


def add(db, text, due="", source="user", untrusted=False) -> dict:
    if db.one("SELECT COUNT(*) n FROM todos WHERE done=0")["n"] >= OPEN_MAX:
        raise ValueError(f"too many open to-dos (max {OPEN_MAX}); finish or delete some first")
    tid = db.insert("todos", text=clean_text(text), due=clean_due(due), source=source, untrusted=int(bool(untrusted)),
                    done=0, created=db.clock.now())
    return db.get("todos", tid)


def update(db, tid: int, data: dict) -> dict:
    row = db.get("todos", tid)
    if row is None:
        raise KeyError(tid)
    change = {}
    if "text" in data:
        change["text"] = clean_text(data["text"])
    if "due" in data:
        change["due"] = clean_due(data["due"])
    if "done" in data:
        if not isinstance(data["done"], bool):
            raise ValueError("done must be true/false")
        change.update(done=int(data["done"]), done_at=db.clock.now() if data["done"] else None)
    if change:
        db.update("todos", tid, **change)
    return db.get("todos", tid)


def board(db) -> dict:
    now = db.clock.dt()
    today = now.date().isoformat()
    todos = db.all("SELECT id, text, due, done, source, created, done_at FROM todos WHERE done=0 "
                   "ORDER BY (due='') , due, id LIMIT 100")
    recent_done = db.all("SELECT id, text, due, done, source, created, done_at FROM todos WHERE done=1 AND done_at>? "
                         "ORDER BY done_at DESC LIMIT 10", (db.clock.now() - 86400,))
    for t in todos:
        t["overdue"] = bool(t["due"]) and t["due"] < today
        t["today"] = t["due"] == today
    goals = []
    for g in db.all("SELECT id, title, next_action FROM goals WHERE parent_id IS NULL AND status='active' "
                    "ORDER BY position, id LIMIT 8"):
        step = db.one("SELECT title FROM goals WHERE parent_id=? AND status!='done' ORDER BY position, id LIMIT 1",
                      (g["id"],))
        nxt = (step or {}).get("title") or g["next_action"]
        if nxt:
            goals.append({"id": g["id"], "title": g["title"], "next": nxt[:200]})
    approvals = db.one("SELECT COUNT(*) n FROM approvals WHERE status='pending'")["n"]
    events = db.all("SELECT id, title, start, location FROM calendar WHERE substr(start,1,10)=? ORDER BY start", (today,))
    from .proactive import recent_activity
    latest = recent_activity(db, 1)
    return {"todos": todos, "done": recent_done, "goals": goals, "approvals": approvals, "today": events,
            "latest": latest[0] if latest else None}


def listing(db, include_done: bool = False) -> str:
    rows = db.all("SELECT * FROM todos WHERE done=0 ORDER BY (due=''), due, id LIMIT 60") + (
        db.all("SELECT * FROM todos WHERE done=1 ORDER BY done_at DESC LIMIT 10") if include_done else [])
    if not rows:
        return "No to-dos."
    lines = [f"[{r['id']}] {'✓ ' if r['done'] else ''}{r['text']}" + (f" (due {r['due']})" if r["due"] else "")
             for r in rows]
    text = "\n".join(lines)
    return wrap_untrusted("todos", text) if any(r["untrusted"] for r in rows) else text
