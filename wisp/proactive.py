"""Proactivity settings: look-back, daily check-in times, the push window and the user's preferences.

Outside the push window nothing proactive is sent: hand-offs wait ("waiting") and are re-checked and delivered
by the first scheduler tick inside the window. Reminders the user set for a time ("urgent") are the exception.
What the agent may do without asking is not stored here: that is the Sentinel's standing permissions (grants),
which only the user creates (from an approval card) and can revoke.
"""
from __future__ import annotations

import json
import re

DEFAULTS = {"lookback": True, "looks": ["08:00", "12:30", "19:00"], "window": ["07:00", "22:00"],
            "likes": "", "dislikes": "", "habits": True, "habit_time": "21:30"}
HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
PREF_CHARS = 600
MAX_LOOKS = 6


def get(db) -> dict:
    raw = db.profile().get("proactive") or "{}"
    try:
        saved = json.loads(raw) if isinstance(raw, str) else dict(raw)
    except ValueError:
        saved = {}
    return {**DEFAULTS, **{k: v for k, v in saved.items() if k in DEFAULTS}}


def validate(data: dict, current: dict) -> dict:
    out = dict(current)
    if "lookback" in data:
        if not isinstance(data["lookback"], bool):
            raise ValueError("lookback must be true/false")
        out["lookback"] = data["lookback"]
    if "looks" in data:
        looks = data["looks"]
        if not isinstance(looks, list) or len(looks) > MAX_LOOKS or not all(isinstance(t, str) and HHMM.match(t) for t in looks):
            raise ValueError(f"looks must be up to {MAX_LOOKS} times like 08:00")
        out["looks"] = sorted(set(looks))
    if "window" in data:
        w = data["window"]
        if not (isinstance(w, list) and len(w) == 2 and all(isinstance(t, str) and HHMM.match(t) for t in w)):
            raise ValueError("window must be two times like [\"07:00\", \"22:00\"] (the same time twice = any time)")
        out["window"] = list(w)
    if "habits" in data:
        if not isinstance(data["habits"], bool):
            raise ValueError("habits must be true/false")
        out["habits"] = data["habits"]
    if "habit_time" in data:
        if not isinstance(data["habit_time"], str) or not HHMM.match(data["habit_time"]):
            raise ValueError("habit_time must be a time like 21:30")
        out["habit_time"] = data["habit_time"]
    for key in ("likes", "dislikes"):
        if key in data:
            v = data[key]
            if not isinstance(v, str) or len(v) > PREF_CHARS:
                raise ValueError(f"{key} must be text up to {PREF_CHARS} characters")
            out[key] = v.strip()
    return out


def put(db, data: dict) -> dict:
    s = validate(data, get(db))
    db.update("profile", 1, proactive=json.dumps(s, ensure_ascii=False))
    return s


def in_window(db, s: dict | None = None) -> bool:
    start, end = (s or get(db))["window"]
    if start == end:
        return True  # no quiet hours
    now = db.clock.dt().strftime("%H:%M")
    return start <= now < end if start < end else (now >= start or now < end)  # supports e.g. 22:00-02:00


def gate(db):
    """Deliverer gate: why a hand-off must wait now, or None."""
    def check(h: dict) -> str | None:
        if h["kind"] == "urgent":
            return None
        s = get(db)
        if not in_window(db, s):
            return f"outside your push window ({s['window'][0]}–{s['window'][1]}); waits for it to open"
        return None
    return check


def recent_activity(db, limit: int = 15) -> list[dict]:
    """What the background side did lately, including the times it decided to stay quiet, so silence is visible.
    Items: {ts, kind: checkin|lookback|task|sent|waiting|quiet, title, detail}. Titles are task/goal titles or
    fixed text; details are fixed text or the first line of a task result (shown as plain text)."""
    out = []
    for a in db.all("SELECT ts, kind, summary FROM activity WHERE kind IN ('checkin','lookback') ORDER BY id DESC LIMIT ?",
                    (limit,)):
        out.append({"ts": a["ts"], "kind": a["kind"], "title": a["summary"], "detail": ""})
    for r in db.all("SELECT r.finished, r.status, r.surfaced, r.summary, t.title FROM task_runs r LEFT JOIN tasks t "
                    "ON t.id=r.task_id WHERE r.status IN ('done','failed','stopped') ORDER BY r.id DESC LIMIT ?", (limit,)):
        first = (r["summary"] or "").strip().splitlines()[0][:160] if (r["summary"] or "").strip() else ""
        first = re.sub(r"^\W*NOTHING NEW\W*", "", first, flags=re.I).strip()  # the outcome already says it
        state = "told you" if r["surfaced"] else ("failed" if r["status"] == "failed" else
                                                    "stopped" if r["status"] == "stopped" else "nothing worth telling you")
        detail = (first or state) if r["status"] == "stopped" else (f"{state}: {first}" if first else state)
        out.append({"ts": r["finished"] or 0, "kind": "task", "title": r["title"] or "Background task", "detail": detail})
    for h in db.all("SELECT created, decided, status, reason, title FROM handoffs ORDER BY id DESC LIMIT ?", (limit,)):
        kind = {"delivered": "sent", "waiting": "waiting", "held": "waiting", "discarded": "quiet"}.get(h["status"], "waiting")
        out.append({"ts": h["decided"] or h["created"], "kind": kind, "title": h["title"],
                    "detail": h["reason"] if kind != "sent" else ""})
    out.sort(key=lambda x: x["ts"] or 0, reverse=True)
    return out[:limit]


def prefs_block(db) -> str:
    """What the user wants from proactive messages: edited in Settings, or by the agent's proactive_prefs tool
    (a Sentinel-checked self write that needs the user's OK after outside content was read)."""
    s = get(db)
    parts = []
    if s["likes"]:
        parts.append(f"The user wants: {s['likes']}")
    if s["dislikes"]:
        parts.append(f"The user does NOT want: {s['dislikes']}")
    return "\n".join(parts)
