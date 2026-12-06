"""Proactive hand-offs: background work never posts to the user directly.

A background run (scheduled task, goal, look-back, check-in) hands over a finished piece plus the facts it relied
on, as they were when it was prepared. Before anything reaches the user the Deliverer reads those facts again:

- the reason is gone (email answered, event over, goal finished, thing deleted)  -> discard;
- the facts changed                                                            -> rebuild from the new facts
  (a fresh finished piece, never the old one plus a correction), or discard;
- the user already heard it (same news recently, or it came up in a chat since) -> discard;
- otherwise                                                                   -> deliver the piece itself, with
  at most one small decision as one-tap options.

Pure information (kind "info") is not sent on its own: it waits and rides along with the next delivery, and
expires if nothing else comes up. Silence is a normal outcome, not a failure.
"""
from __future__ import annotations

import asyncio
import difflib
import re

from .clip import clip
from .guard import wrap_untrusted
from .lang import say

KINDS = ("awaited", "urgent", "done", "decision", "info")
SOLO = {"awaited", "urgent", "done", "decision"}  # worth a message of its own
DEDUPE = {"done", "decision", "info"}  # what the user asked for / urgent news is never "already told"
HELD_TTL = 48 * 3600
TOLD_WINDOW = 3 * 86400
SIMILAR = 0.8
MAX_REFS = 12
MAX_OPTIONS = 4

REBUILD_PROMPT = """HANDOFF REBUILD. Earlier you prepared the piece below for the user in the background. Some of
the facts it relied on have changed since (prepared view vs. current view below). Write the piece again so it is
correct as of now: a finished piece in its final form, not the old one with a correction attached, and don't
mention that it was updated. If the change means there is no longer a reason to tell the user, reply exactly SKIP.
Reply with the piece only."""


# -- facts: what a piece depends on, read now ----------------------------------------------
def _addr(sender: str) -> str:
    m = re.search(r"<([^>]+)>", sender or "")
    return (m.group(1) if m else sender or "").strip().lower()


def view(db, ref: str) -> dict:
    """The current state of one dependency, e.g. 'mail:5', 'event:2', 'goal:3', 'task:1'."""
    kind, _, raw = ref.partition(":")
    try:
        rid = int(raw)
    except ValueError:
        return {"exists": False}
    if kind == "mail":
        row = db.get("mail", rid)
        if row is None:
            return {"exists": False}
        sender = _addr(row["sender"])
        replied = bool(sender) and db.one(
            "SELECT 1 FROM mail WHERE folder='sent' AND lower(recipient) LIKE ? AND ts>=? LIMIT 1",
            (f"%{sender}%", row["ts"])) is not None
        return {"exists": True, "replied": replied, "subject": row["subject"][:200]}
    if kind == "event":
        row = db.get("calendar", rid)
        if row is None:
            return {"exists": False}
        now = db.clock.dt().isoformat(timespec="minutes")
        return {"exists": True, "title": row["title"], "start": row["start"], "end": row["end"],
                "location": row["location"], "over": row["end"] < now}
    if kind == "goal":
        row = db.get("goals", rid)
        if row is None:
            return {"exists": False}
        return {"exists": True, "status": row["status"], "run_state": row["run_state"],
                "next_action": row["next_action"][:200]}
    if kind == "task":
        row = db.get("tasks", rid)
        return {"exists": row is not None, "enabled": bool(row and row["enabled"])}
    if kind == "todo":
        row = db.get("todos", rid)
        return {"exists": row is not None, "done": bool(row and row["done"]), "due": (row or {}).get("due", "")}
    if kind == "thread":
        row = db.get("threads", rid)
        if row is None:
            return {"exists": False}
        last = db.one("SELECT MAX(id) m FROM messages WHERE thread_id=? AND role='user'", (rid,))["m"]
        return {"exists": True, "last_user": int(last or 0)}
    return {"exists": False}


def gone(ref: str, before: dict, now: dict) -> str | None:
    """Why the reason to tell the user no longer holds, or None."""
    kind = ref.split(":", 1)[0]
    if before.get("exists") and not now.get("exists"):
        return f"{ref} no longer exists"
    if kind == "mail" and now.get("replied") and not before.get("replied"):
        return "you already replied to that email"
    if kind == "event" and now.get("over") and not before.get("over"):
        return "the event is already over"
    if kind == "goal" and now.get("status") in ("done", "cancelled", "archived") and now.get("status") != before.get("status"):
        return "the goal is already finished"
    if kind == "goal" and before.get("run_state") in ("waiting_user", "blocked") and now.get("run_state") == "active":
        return "the goal already moved on"
    if kind == "task" and before.get("enabled") and not now.get("enabled"):
        return "the task was turned off"
    if kind == "todo" and now.get("done") and not before.get("done"):
        return "you already checked off that to-do"
    if kind == "thread" and now.get("last_user") != before.get("last_user"):
        return "the conversation continued"  # it'll be looked at again once it goes quiet
    return None


# -- submitting --------------------------------------------------------------------------
def submit(db, origin: str, origin_id: int | None, title: str, artifact: str, refs=(), kind: str = "info",
           question: str = "", options=(), untrusted: bool = True, tainted: bool = True,
           views: dict | None = None) -> int:
    """Record a finished piece and the facts it relied on, snapshotted now (when prepared). `views` gives
    snapshots taken earlier, e.g. the conversation as it was when a look-back started."""
    kind = kind if kind in KINDS else "info"
    views = dict(views or {})
    refs = list(dict.fromkeys([*views, *(r for r in refs if isinstance(r, str))]))[:MAX_REFS]
    opts = [re.sub(r"\s+", " ", str(o)).strip()[:60] for o in options if str(o).strip()][:MAX_OPTIONS]
    return db.insert("handoffs", origin=origin, origin_id=origin_id, title=str(title)[:120],
                     artifact=clip(str(artifact), 20000), question=str(question).strip()[:300] if opts or question else "",
                     options=opts, kind=kind, refs={r: views.get(r) or view(db, r) for r in refs},
                     untrusted=int(bool(untrusted)),
                     tainted=int(bool(tainted)), status="pending", created=db.clock.now())


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", text.lower())).strip()[:2000]


class Deliverer:
    def __init__(self, agent):
        self.agent, self.db = agent, agent.db
        self.gate = None  # quiet hours: callable(handoff) -> reason to wait, or None
        self.lock = asyncio.Lock()

    # -- checks ------------------------------------------------------------------------------
    def stale(self, h: dict) -> tuple[str | None, dict]:
        """(reason it's gone or None, {ref: (before, now)} for refs that changed)."""
        changed = {}
        for ref, before in (h["refs"] or {}).items():
            now = view(self.db, ref)
            why = gone(ref, before, now)
            if why:
                return why, {}
            if now != before:
                changed[ref] = (before, now)
        return None, changed

    def already_told(self, h: dict) -> str | None:
        if h["kind"] not in DEDUPE:
            return None
        # It came up in a chat after the piece was prepared (the user may have handled it already), or another
        # proactive message already told the user about the same email recently.
        recent_since = self.db.clock.now() - TOLD_WINDOW
        for ref, before in (h["refs"] or {}).items():
            if ref.startswith("mail:"):
                mid = ref[5:]
                subject = [before["subject"]] if len(before.get("subject", "")) >= 8 else []
                for n in [f"（#{mid}）", f"(#{mid})", f"email #{mid}", f"mail #{mid}", f"邮件 #{mid}", *subject]:
                    exact = re.compile(re.escape(n) + (r"(?!\d)" if n[-1].isdigit() else ""))  # #1 isn't #12
                    rows = self.db.all("SELECT content FROM messages WHERE created>? AND kind IN ('text','proactive') "
                                       "AND instr(content, ?) > 0 LIMIT 20", (h["created"], n))
                    if any(exact.search(r["content"]) for r in rows):
                        return "it already came up in a chat"
                for n in subject:
                    if self.db.one("SELECT 1 FROM messages WHERE created>? AND role='agent' AND kind='proactive' "
                                   "AND instr(content, ?) > 0 LIMIT 1", (recent_since, n)):
                        return "you were already told this"
        # The same news was told recently.
        mine = _norm(h["artifact"])
        recent = self.db.all("SELECT content FROM messages WHERE role='agent' AND kind IN ('text','proactive') "
                             "AND created>? ORDER BY id DESC LIMIT 60", (self.db.clock.now() - TOLD_WINDOW,))
        for m in recent:
            if difflib.SequenceMatcher(None, mine, _norm(m["content"])).ratio() >= SIMILAR:
                return "you were already told this"
        return None

    async def rebuild(self, h: dict, changed: dict) -> str | None:
        """A fresh piece written from the current facts (no tools), or None to drop it."""
        lines = [f"- {ref}: prepared {before} / now {now}" for ref, (before, now) in changed.items()]
        body = f"Title: {h['title']}\n\nPiece:\n{h['artifact']}\n\nChanged facts:\n" + "\n".join(lines)
        brain = self.agent.brain.pick("executor") if hasattr(self.agent.brain, "pick") else self.agent.brain
        try:
            reply = await brain.complete([{"role": "system", "content": REBUILD_PROMPT},
                                          {"role": "user", "content": wrap_untrusted("handoff", body)
                                           if h["untrusted"] else body}], [])  # no tools: rewrite only
        except Exception:
            return None  # can't check it against the new facts: don't send a possibly wrong piece
        usage = reply.usage or {}
        self.db.insert("brain_usage", ts=self.db.clock.now(), role="handoff",
                       brain=getattr(brain, "label", getattr(brain, "name", "brain")),
                       prompt_tokens=int(usage.get("prompt_tokens", 0)),
                       completion_tokens=int(usage.get("completion_tokens", 0)), reason="handoff rebuild")
        text = (reply.content or "").strip()
        return None if not text or text.upper().startswith("SKIP") else text

    # -- outcome -----------------------------------------------------------------------------
    def _close(self, h: dict, status: str, reason: str = "", **extra) -> str:
        self.db.update("handoffs", h["id"], status=status, reason=reason[:300], decided=self.db.clock.now(), **extra)
        if status == "discarded":
            self.db.log("handoff", f"Kept quiet about “{h['title']}”: {reason}", None, handoff_id=h["id"])
        self.agent.bus.publish("handoffs")
        return status

    async def _verify(self, h: dict) -> tuple[str, str]:
        """('ok', artifact) or ('discard', reason)."""
        why, changed = self.stale(h)
        if why:
            return "discard", why
        artifact = h["artifact"]
        if changed:
            artifact = await self.rebuild(h, changed)
            if artifact is None:
                return "discard", "the facts changed and it no longer needs saying"
            self.db.update("handoffs", h["id"], artifact=artifact,
                           refs={r: view(self.db, r) for r in (h["refs"] or {})})
            h = {**h, "artifact": artifact}
        told = self.already_told(h)
        if told:
            return "discard", told
        return "ok", artifact

    async def process(self, hid: int) -> str:
        """Verify one hand-off now and deliver, hold or discard it. Returns the new status."""
        async with self.lock:  # one at a time: overlapping process/flush calls must not deliver a piece twice
            return await self._process(hid)

    async def _process(self, hid: int) -> str:
        h = self.db.get("handoffs", hid)  # re-read under the lock: another call may have settled it already
        if h is None or h["status"] not in ("pending", "held", "waiting"):
            return h["status"] if h else "missing"
        if h["origin"] in ("lookback", "look") and self.db.profile()["proactivity"] == "off":
            return self._close(h, "discarded", "you turned proactive messages off")
        wait = self.gate(h) if self.gate else None
        if wait:
            if h["status"] != "waiting":
                self.db.update("handoffs", hid, status="waiting", reason=wait[:300])
            return "waiting"
        verdict, artifact = await self._verify(h)
        if verdict == "discard":
            return self._close(h, "discarded", artifact)
        if h["kind"] not in SOLO:
            if h["status"] != "held":
                self.db.update("handoffs", hid, status="held", reason="information only: waits for something worth a message")
            return "held"
        return await self._deliver({**h, "artifact": artifact})

    async def _deliver(self, h: dict) -> str:
        extras = []
        for other in self.db.all("SELECT * FROM handoffs WHERE status='held' AND id!=? ORDER BY id", (h["id"],)):
            if self.db.clock.now() - other["created"] > HELD_TTL:
                self._close(other, "discarded", "information only and nothing else came up")
                continue
            verdict, art = await self._verify(other)
            if verdict == "discard":
                self._close(other, "discarded", art)
            else:
                extras.append((other, art))
        text = h["artifact"].strip()
        if extras:
            text += say(self.db, "\n\n**Also:**\n", "\n\n**另外：**\n") + "\n".join(
                f"- **{o['title']}**: {a.strip()}" for o, a in extras)
        untrusted = bool(h["untrusted"]) or any(o["untrusted"] for o, _ in extras)
        tainted = bool(h["tainted"]) or any(o["tainted"] for o, _ in extras)
        main = self.db.main_thread_id
        # A background piece carries private data and/or outside content into Main's history.
        flags = {**({"tainted": 1} if tainted else {}), **({"untrusted": 1} if untrusted else {})}
        if flags:
            self.db.update("threads", main, **flags)
        msg = self.agent.post_message(main, "agent", "proactive", text,
                                      {"handoff_id": h["id"], "origin": h["origin"], "task_title": h["title"],
                                       **({"task_id": h["origin_id"]} if h["origin"] == "task" else {}),
                                       **({"goal_id": h["origin_id"]} if h["origin"] == "goal" else {})},
                                      untrusted=untrusted)
        if h["question"] and h["options"]:  # one small decision, as one-tap answers
            self.agent.post_message(main, "agent", "options", h["question"], {"options": h["options"],
                                                                              "handoff_id": h["id"]},
                                    untrusted=untrusted)
        for o, _ in extras:
            self._close(o, "delivered", "rode along with another update", message_id=msg["id"])
        self.db.log("proactive", f"Told you about “{h['title']}”", None, handoff_id=h["id"],
                    **({"task_id": h["origin_id"]} if h["origin"] == "task" else {}))
        return self._close(h, "delivered", message_id=msg["id"])

    async def flush(self) -> None:
        """Re-check everything still waiting (e.g. when the push window opens), and anything a restart left
        half-done ('pending')."""
        async with self.lock:
            for h in self.db.all("SELECT id FROM handoffs WHERE status IN ('pending','waiting') ORDER BY id"):
                await self._process(h["id"])


def recent(db, limit: int = 30) -> list[dict]:
    return db.all("SELECT id, origin, origin_id, title, kind, status, reason, created, decided FROM handoffs "
                  "ORDER BY id DESC LIMIT ?", (limit,))


__all__ = ["Deliverer", "submit", "view", "gone", "recent", "KINDS"]
