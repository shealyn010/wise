"""Idea generation: concrete, actionable suggestions derived from goals, inbox, calendar and memory."""
from __future__ import annotations


from .db import DB
from .lang import is_zh

STARTERS = [
    ("Triage my inbox", "Summarize what's new and what needs a reply.", "Triage my inbox"),
    ("Plan the week ahead", "See your calendar for the next 7 days at a glance.", "What's on my calendar this week?"),
    ("Build a spending tracker", "A small interactive app to log expenses by category.", "Make me a spending tracker"),
    ("Watch my inbox for me", "Check new mail every hour and only ping you when it matters.",
     "Monitor my inbox every 60 minutes"),
]
# Chinese mode: titles, descriptions and the message sent on "start" are all Chinese (the message is sent as the user's).
STARTERS_ZH = [
    ("整理收件箱", "总结有什么新邮件、哪些需要回复。", "帮我整理一下收件箱"),
    ("规划这一周", "一眼看清接下来 7 天的日程。", "这周我的日历上有什么？"),
    ("做个记账表", "一个按类别记录支出的小应用。", "帮我做一个记账表"),
    ("帮我盯着收件箱", "每小时看一次新邮件，有要紧的才提醒你。", "每 60 分钟帮我看一下收件箱"),
]


def generate(db: DB) -> list[int]:
    """Reconcile rule-based ideas with the current state.

    Adds ideas that now apply, retires untouched generated ideas that no longer apply, and never
    resurrects ideas the user already started or dismissed. Returns ids of newly added ideas.
    """
    new: list[tuple[str, str, str, int | None]] = []
    zh = is_zh(db)

    for g in db.all("SELECT * FROM goals WHERE parent_id IS NULL AND status='active'"):
        has_task = db.one("SELECT id FROM tasks WHERE goal_id=?", (g["id"],))
        nxt = db.one("SELECT title FROM goals WHERE parent_id=? AND status='active' ORDER BY position", (g["id"],))
        if not has_task:
            new.append((f"每周回顾「{g['title']}」", "我每周看一次进展，并提醒你下一步。",
                        f"每周回顾一次目标 #{g['id']} 的进展，并建议下一步", g["id"]) if zh else
                       (f"Weekly check-in for “{g['title']}”", "I'll review progress every week and nudge the next step.",
                        f"Every week, review progress on goal #{g['id']} and suggest the next step", g["id"]))
        if nxt:
            new.append((f"下一步：{nxt['title']}", f"来自你的目标「{g['title']}」。",
                        f"帮我推进目标「{g['title']}」的下一步：{nxt['title']}", g["id"]) if zh else
                       (f"Next step: {nxt['title']}", f"For your goal “{g['title']}”.",
                        f"Help me with the next step of my goal “{g['title']}”: {nxt['title']}", g["id"]))

    unread = db.one("SELECT COUNT(*) AS n FROM mail WHERE folder='inbox' AND unread=1")["n"]
    if unread >= 3:
        new.append((f"清理 {unread} 封未读邮件", "我来总结一下，并标出需要你处理的。", "帮我整理一下收件箱", None) if zh else
                   (f"Clear {unread} unread emails", "I'll summarize them and flag anything that needs you.",
                    "Triage my inbox", None))
    nxt_event = db.one("SELECT * FROM calendar WHERE start >= ? ORDER BY start",
                       (db.clock.dt().isoformat(timespec="minutes"),))
    if nxt_event:
        when = nxt_event['start'].replace('T', ' ')
        new.append((f"为「{nxt_event['title']}」做准备", f"时间：{when}。",
                    f"帮我列一个「{nxt_event['title']}」的准备清单", None) if zh else
                   (f"Prep for “{nxt_event['title']}”", f"Coming up {when}.",
                    f"Make me a checklist to prepare for {nxt_event['title']}", None))
    if not db.one("SELECT id FROM goals LIMIT 1"):
        new.append(("定下第一个目标", "告诉我你想实现什么，我来做计划。", "帮我在夏天前存下 2000 美元", None) if zh else
                   ("Set your first goal", "Tell me something you want to achieve and I'll make a plan.",
                    "Help me save $2,000 by summer", None))
    for title, body, prompt in (STARTERS_ZH if zh else STARTERS):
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
