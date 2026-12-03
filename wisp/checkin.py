"""Scheduled check-ins: a few times a day, look at what changed in the user's world and hand over anything worth
saying. What changed is gathered by code (new mail since the last check-in, the next 18 hours of calendar, goals
that are stuck or waiting on the user); if nothing changed, no model is called at all. Otherwise a clean-context
background copy decides, and its piece goes through the hand-off checks like everything else.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from . import handoff, proactive
from .guard import wrap_untrusted
from .lookback import parse_piece

LATE = 90 * 60  # a slot missed by more than this (machine asleep) is skipped, not run late
HORIZON = timedelta(hours=18)

INSTRUCTION = "Check in on what changed for the user and decide whether anything is worth telling them."
GUIDE = """## Check-in (you are a private background copy)
Below is what changed since the last check-in. You can't message the user. Use your tools to look closer if needed
(e.g. read an email by id); lasting changes still need the user's OK. Hand over at most one finished piece, and only
if it changes what the user knows or decides today: a reply they're waiting for arrived, a plan changed, something
needs doing soon. Never summarise routine mail. Silence is the normal outcome.

End your final answer in exactly one of these forms:
NOTHING
or
KIND: done | decision | info
TITLE: <a few words>
QUESTION: <one small question, only for KIND decision>
OPTIONS: <answer 1> | <answer 2>   (at most 4, only with QUESTION)
---
<the finished piece itself, written to the user>"""


class CheckIn:
    def __init__(self, db, agent):
        self.db, self.agent = db, agent
        self.running = False

    def _last(self) -> float:
        row = self.db.one("SELECT MAX(ts) t FROM activity WHERE kind='checkin'")
        return float(row["t"] or 0)

    def due_slot(self, now: float) -> float | None:
        """The check-in time that is due now (as a timestamp), or None."""
        if self.running or self.db.profile()["proactivity"] == "off":
            return None
        today = self.db.clock.local(now).replace(second=0, microsecond=0)
        last = self._last()
        for hhmm in sorted(proactive.get(self.db)["looks"], reverse=True):
            h, m = map(int, hhmm.split(":"))
            slot = self.db.clock.stamp(today.replace(hour=h, minute=m))
            if slot <= now:
                return slot if now - slot <= LATE and last < slot else None
        return None

    def changes(self, since: float, now: float) -> tuple[str, list[str], bool]:
        """(what changed as text, {ref: words that show a piece is about it}, contains outside content)."""
        parts, cues, untrusted = [], {}, False
        mail = self.db.all("SELECT id, sender, subject, ts FROM mail WHERE folder='inbox' AND ts>? AND ts<=? "
                           "AND (source!='demo' OR NOT EXISTS (SELECT 1 FROM mail WHERE source='imap')) "
                           "ORDER BY ts DESC LIMIT 15", (since, now))
        if mail:
            lines = "\n".join(f"[{m['id']}] {m['sender']} — {m['subject']}" for m in mail)
            parts.append("### New email (ids for mail_read)\n" + wrap_untrusted("mail:list", lines))
            for m in mail:
                cues[f"mail:{m['id']}"] = [m["subject"][:24], handoff._addr(m["sender"])]
            untrusted = True
        start = self.db.clock.local(now)
        events = self.db.all("SELECT * FROM calendar WHERE start>=? AND start<=? ORDER BY start",
                             (start.isoformat(timespec="minutes"), (start + HORIZON).isoformat(timespec="minutes")))
        if events:
            parts.append("### Coming up\n" + "\n".join(
                f"[event {e['id']}] {e['start'].replace('T', ' ')} {e['title']}" + (f" @ {e['location']}" if e["location"] else "")
                for e in events))
            cues.update({f"event:{e['id']}": [e["title"]] for e in events})
        first_today = self.db.clock.local(since).date() < start.date()  # due to-dos: once a day, not every check-in
        due = self.db.all("SELECT id, text, due FROM todos WHERE done=0 AND due!='' AND due<=? ORDER BY due LIMIT 10",
                          (start.date().isoformat(),)) if first_today else []
        if due:
            lines = "\n".join(f"[todo {t['id']}] {t['text']} (due {t['due']})" for t in due)
            agent_wrote = self.db.one("SELECT 1 FROM todos WHERE done=0 AND due!='' AND due<=? AND untrusted=1 LIMIT 1",
                                      (start.date().isoformat(),))
            parts.append("### To-dos due today or overdue\n" + (wrap_untrusted("todos", lines) if agent_wrote else lines))
            untrusted = untrusted or bool(agent_wrote)
            cues.update({f"todo:{t['id']}": [t["text"][:24]] for t in due})
        goals = self.db.all("SELECT id, title, run_state, blockers FROM goals WHERE parent_id IS NULL AND status='active' "
                            "AND run_state IN ('waiting_user','blocked')")
        if goals:
            parts.append("### Goals that are stuck or waiting on the user\n" + "\n".join(
                f"[goal {g['id']}] {g['title']} — {g['run_state']}" for g in goals))
            cues.update({f"goal:{g['id']}": [g["title"]] for g in goals})
        return "\n\n".join(parts), cues, untrusted

    async def run(self, slot: float | None = None) -> int | None:
        if self.running:
            return None
        self.running = True
        try:
            now = self.db.clock.now()
            since = self._last() or now - 12 * 3600
            text, cues, untrusted = self.changes(since, now)
            self.db.log("checkin", "Checked in on what changed" if text else "Checked in: nothing changed", None,
                        slot=slot)
            if not text:
                return None  # nothing changed: no model call at all
            prefs = proactive.prefs_block(self.db)
            extra = GUIDE + (f"\n\n{prefs}" if prefs else "") + "\n\n## What changed\n" + text
            # Mail and goal state are private data; mail is outside content.
            result, ctx = await self.agent.background(INSTRUCTION, extra_system=extra, tainted=True, untrusted=untrusted,
                                                      on_ctx=lambda c: setattr(c, "no_asks", True))
            piece = parse_piece(result)
            if piece is None:
                return None
            # The piece depends only on what it is about: an unrelated email being answered mustn't silence it.
            about = f"{piece['title']}\n{piece['artifact']}".lower()
            refs = [r for r, words in cues.items() if any(len(w) >= 4 and w.lower() in about for w in words)]
            hid = handoff.submit(self.db, "look", None, piece["title"], piece["artifact"], [*refs, *ctx.refs],
                                 kind=piece["kind"], question=piece["question"], options=piece["options"],
                                 untrusted=ctx.untrusted_seen, tainted=True)
            await self.agent.deliverer.process(hid)
            return hid
        finally:
            self.running = False
