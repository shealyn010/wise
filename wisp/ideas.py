"""Idea generation: concrete, actionable suggestions derived from goals, inbox, calendar and memory."""
from __future__ import annotations


from .db import DB

STARTERS = [
    ("Triage my inbox", "Summarize what's new and what needs a reply.", "Triage my inbox"),
    ("Plan the week ahead", "See your calendar for the next 7 days at a glance.", "What's on my calendar this week?"),
    ("Build a spending tracker", "A small interactive app to log expenses by category.", "Make me a spending tracker"),
    ("Watch my inbox for me", "Check new mail every hour and only ping you when it matters.",
     "Monitor my inbox every 60 minutes"),
]


def generate(db: DB) -> list[int]:
    """Reconcile rule-based ideas with the current state.

    Adds ideas that now apply, retires untouched generated ideas that no longer apply, and never
    resurrects ideas the user already started or dismissed. Returns ids of newly added ideas.
    """
    new: list[tuple[str, str, str, int | None]] = []

    for g in db.all("SELECT * FROM goals WHERE parent_id IS NULL AND status='active'"):
        has_task = db.one("SELECT id FROM tasks WHERE goal_id=?", (g["id"],))
        nxt = db.one("SELECT title FROM goals WHERE parent_id=? AND status='active' ORDER BY position", (g["id"],))
        if not has_task:
            new.append((f"Weekly check-in for “{g['title']}”", "I'll review progress every week and nudge the next step.",
                        f"Every week, review progress on goal #{g['id']} and suggest the next step", g["id"]))
        if nxt:
            new.append((f"Next step: {nxt['title']}", f"For your goal “{g['title']}”.",
                        f"Help me with the next step of my goal “{g['title']}”: {nxt['title']}", g["id"]))

    unread = db.one("SELECT COUNT(*) AS n FROM mail WHERE folder='inbox' AND unread=1")["n"]
    if unread >= 3:
        new.append((f"Clear {unread} unread emails", "I'll summarize them and flag anything that needs you.",
                    "Triage my inbox", None))
    nxt_event = db.one("SELECT * FROM calendar WHERE start >= ? ORDER BY start",
                       (db.clock.dt().isoformat(timespec="minutes"),))
    if nxt_event:
        new.append((f"Prep for “{nxt_event['title']}”", f"Coming up {nxt_event['start'].replace('T', ' ')}.",
                    f"Make me a checklist to prepare for {nxt_event['title']}", None))
    if not db.one("SELECT id FROM goals LIMIT 1"):
        new.append(("Set your first goal", "Tell me something you want to achieve and I'll make a plan.",
                    "Help me save $2,000 by summer", None))
    for title, body, prompt in STARTERS:
        new.append((title, body, prompt, None))

    wanted = {t for t, *_ in new}
    for row in db.all("SELECT id, title FROM ideas WHERE status='new' AND source='wisp'"):
        if row["title"] not in wanted:
            db.execute("DELETE FROM ideas WHERE id=?", (row["id"],))
    existing = {r["title"] for r in db.all("SELECT title FROM ideas")}
    ids = []
    for title, body, prompt, goal_id in new:
        if title in existing:
            continue
        existing.add(title)
        ids.append(db.insert("ideas", title=title, body=body, prompt=prompt, goal_id=goal_id, source="wisp",
                             created=db.clock.now()))
    return ids
