"""Reminders: at the time the user chose, their words are pushed as they are.

One-time ('+10m', '18:30', 'tomorrow 8:00') or repeating at fixed clock times ('9:20, 13:30' every weekday). No
model runs when a reminder fires, so it is instant, short and costs nothing; it is not re-checked or de-duplicated
like background results (the user asked for exactly this message at exactly this time), and it fires even outside
the push window. A repeating reminder is one row: after each push its `due` moves on to the next time, so a week of
reminders is one call and one approval, never a batch of one-offs.
"""
from __future__ import annotations

import re
from datetime import datetime, time, timedelta

from .lang import say

MAX_TEXT = 200
MAX_AHEAD = 366 * 86400
MAX_TIMES = 12
LATE = 300  # seconds: a reminder sent later than this (Wise was closed) says when it was due
CLOCK_RE = re.compile(r"^(?:(today|tomorrow|今天|明天)\s*)?(\d{1,2})[:：](\d{2})$", re.I)
REL_RE = re.compile(r"^\+?\s*(\d+(?:\.\d+)?)\s*(m|mins?|minutes?|分钟|h|hrs?|hours?|小时|d|days?|天)$", re.I)
UNITS = {"m": 60, "分": 60, "h": 3600, "小": 3600, "d": 86400, "天": 86400}
TIME_RE = re.compile(r"(\d{1,2})[:：](\d{2})")
ALL_DAYS, WEEKDAYS, WEEKENDS = "0123456", "01234", "56"
REPEAT_WORDS = {"daily": ALL_DAYS, "every day": ALL_DAYS, "everyday": ALL_DAYS, "每天": ALL_DAYS, "每日": ALL_DAYS,
                "weekdays": WEEKDAYS, "workdays": WEEKDAYS, "工作日": WEEKDAYS, "每个工作日": WEEKDAYS,
                "周一至周五": WEEKDAYS, "周一到周五": WEEKDAYS, "weekends": WEEKENDS, "周末": WEEKENDS}
DAY_EN = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
DAY_ZH = "一二三四五六日"


def parse(when: str, now: float, clock) -> float:
    """'+10m', '2h', '10分钟', '18:30', 'tomorrow 8:00', '明天 8:00' or an ISO date/time in the user's time zone."""
    w = str(when or "").strip()
    if m := REL_RE.match(w):
        return now + float(m.group(1)) * UNITS[m.group(2)[0].lower()]
    if m := CLOCK_RE.match(w):
        day, hour, minute = (m.group(1) or "").lower(), int(m.group(2)), int(m.group(3))
        if hour > 23 or minute > 59:
            raise ValueError(f"unusable time {w!r}")
        base = clock.local(now)
        at = base.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if day in ("tomorrow", "明天"):
            at += timedelta(days=1)
        elif not day and clock.stamp(at) <= now:
            at += timedelta(days=1)  # "18:30" when it's already later today means tomorrow
        return clock.stamp(at)
    try:
        dt = datetime.fromisoformat(w.replace(" ", "T", 1) if re.match(r"^\d{4}-\d{2}-\d{2} \d", w) else w)
    except ValueError:
        raise ValueError(f"unusable time {w!r}: use '+10m', '18:30', 'tomorrow 8:00' or 'YYYY-MM-DD HH:MM'") from None
    return clock.stamp(dt)  # a time without a zone is the user's own wall-clock time


def parse_repeat(repeat: str) -> str:
    """'daily' / 'weekdays' / 'weekends' / 'mon,wed' / '每天' / '工作日' / '周一,周三' -> weekday digits (Mon=0)."""
    r = re.sub(r"\s+", " ", str(repeat or "")).strip().lower()
    if not r:
        return ""
    if r in REPEAT_WORDS:
        return REPEAT_WORDS[r]
    days = set()
    for tok in filter(None, re.split(r"[,，、;；/ ]+", r)):
        tok = re.sub(r"^(?:每)?(?:周|星期|礼拜)", "", tok)
        if tok[:3] in DAY_EN:
            days.add(DAY_EN.index(tok[:3]))
        elif len(tok) == 1 and (tok in DAY_ZH or tok == "天"):
            days.add(6 if tok == "天" else DAY_ZH.index(tok))
        else:
            raise ValueError(f"unusable repeat {repeat!r}: use 'daily', 'weekdays', 'weekends' or days like 'mon,thu'")
    return "".join(str(d) for d in sorted(days))


def parse_times(when: str) -> list[str]:
    """'9:20, 10:30 / 13:30' -> ['09:20', '10:30', '13:30']: clock times only."""
    w = str(when or "")
    found = TIME_RE.findall(w)
    if not found or re.sub(r"[\s,，、;；/和及and]+", "", TIME_RE.sub("", w)):
        raise ValueError("a repeating reminder needs clock times, e.g. '9:20, 13:30'")
    out = set()
    for h, m in found:
        if int(h) > 23 or int(m) > 59:
            raise ValueError(f"unusable time {h}:{m}")
        out.add(f"{int(h):02d}:{m}")
    if len(out) > MAX_TIMES:
        raise ValueError(f"at most {MAX_TIMES} times a day")
    return sorted(out)


def next_due(days: str, times: list[str], after: float, clock) -> float:
    """The first of `times` on one of `days` strictly after `after` (the user's wall clock)."""
    base = clock.local(after).date()
    for d in range(8):
        day = base + timedelta(days=d)
        if str(day.weekday()) not in days:
            continue
        for t in times:
            h, m = map(int, t.split(":"))
            ts = clock.stamp(datetime.combine(day, time(h, m)))
            if ts > after:
                return ts
    raise ValueError("no upcoming time")  # unreachable while days and times are non-empty


def _clean_text(text) -> str:
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    if not text:
        raise ValueError("what should I remind you of?")
    if len(text) > MAX_TEXT:
        raise ValueError(f"keep the reminder under {MAX_TEXT} characters")
    return text


def validate(db, text, when) -> tuple[str, float]:
    text = _clean_text(text)
    now = db.clock.now()
    due = parse(when, now, db.clock)
    if due < now - 60:
        raise ValueError("that time has already passed")
    if due > now + MAX_AHEAD:
        raise ValueError("at most a year ahead")
    return text, max(due, now)


def add(db, text, when, untrusted: bool = False, thread_id: int | None = None) -> dict:
    """One one-time reminder."""
    text, due = validate(db, text, when)
    rid = db.insert("reminders", text=text, due=due, status="pending", created=db.clock.now(),
                    untrusted=int(bool(untrusted)), thread_id=thread_id)
    return db.get("reminders", rid)


def create(db, text, when, repeat: str = "", untrusted: bool = False, thread_id: int | None = None) -> list[dict]:
    """What the remind tool does: a repeating reminder (one row), or one-time reminders at one or more times."""
    days = parse_repeat(repeat)
    if days:
        text, times = _clean_text(text), parse_times(when)
        due = next_due(days, times, db.clock.now(), db.clock)
        rid = db.insert("reminders", text=text, due=due, status="pending", created=db.clock.now(),
                        untrusted=int(bool(untrusted)), thread_id=thread_id, repeat=days, times=",".join(times))
        return [db.get("reminders", rid)]
    parts = [p for p in re.split(r"[,，、;；]+", str(when or "")) if p.strip()] or [""]
    if len(parts) > MAX_TIMES:
        raise ValueError(f"at most {MAX_TIMES} times at once")
    checked = [validate(db, text, p) for p in parts]  # all or nothing
    return [db.get("reminders", db.insert("reminders", text=t, due=d, status="pending", created=db.clock.now(),
                                          untrusted=int(bool(untrusted)), thread_id=thread_id))
            for t, d in checked]


def when_text(db, due: float) -> str:
    at, now = db.clock.local(due), db.clock.local(db.clock.now())
    if at.date() == now.date():
        return at.strftime("%H:%M")
    if at.date() == (now + timedelta(days=1)).date():
        return say(db, "tomorrow ", "明天 ") + at.strftime("%H:%M")
    return at.strftime("%Y-%m-%d %H:%M")


def repeat_text(db, days: str) -> str:
    named = {ALL_DAYS: ("daily", "每天"), WEEKDAYS: ("weekdays", "工作日"), WEEKENDS: ("weekends", "周末")}
    if days in named:
        return say(db, *named[days])
    return say(db, ",".join(DAY_EN[int(d)].title() for d in days), "、".join("周" + DAY_ZH[int(d)] for d in days))


def describe(db, r: dict) -> str:
    """'18:30' for a one-time reminder; '工作日 09:20 / 13:30（下次 明天 09:20）' for a repeating one."""
    if not r.get("repeat"):
        return when_text(db, r["due"])
    times = " / ".join(r["times"].split(","))
    return f"{repeat_text(db, r['repeat'])} {times}" + say(db, f" (next {when_text(db, r['due'])})",
                                                          f"（下次 {when_text(db, r['due'])}）")


def pending(db) -> list[dict]:
    return db.all("SELECT * FROM reminders WHERE status='pending' ORDER BY due")


def listing(db) -> str:
    rows = pending(db)
    return "\n".join(f"[{r['id']}] {describe(db, r)} — {r['text']}" for r in rows) or "No reminders."


def cancel(db, rid: int) -> bool:
    return bool(db.execute("UPDATE reminders SET status='cancelled' WHERE id=? AND status='pending'", (rid,)).rowcount)


async def fire_due(agent, now: float | None = None) -> int:
    """Push every reminder that is due. Each is claimed before it is posted, so it is sent exactly once; a repeating
    one moves on to its next time after now (Wise closed for days: one late push, not a backlog)."""
    db = agent.db
    now = now or db.clock.now()
    sent = 0
    for r in db.all("SELECT * FROM reminders WHERE status='pending' AND due<=? ORDER BY due", (now,)):
        if r["repeat"]:
            nxt = next_due(r["repeat"], r["times"].split(","), now, db.clock)
            claimed = db.execute("UPDATE reminders SET due=?, sent=? WHERE id=? AND status='pending' AND due=?",
                                 (nxt, now, r["id"], r["due"])).rowcount
        else:
            claimed = db.execute("UPDATE reminders SET status='sent', sent=? WHERE id=? AND status='pending'",
                                 (now, r["id"])).rowcount
        if not claimed:
            continue
        late = now - r["due"] > LATE
        head = say(db, "⏰ Reminder", "⏰ 提醒") + (say(db, f" (due {when_text(db, r['due'])})",
                                                       f"（原定 {when_text(db, r['due'])}）") if late else "")
        main = db.main_thread_id
        untrusted = bool(r["untrusted"])  # written after outside content: keeps that label in Main
        if untrusted:
            db.update("threads", main, untrusted=1)
        agent.post_message(main, "agent", "proactive", f"{head}{say(db, ': ', '：')}{r['text']}",
                           {"origin": "reminder", "reminder_id": r["id"]}, untrusted=untrusted)
        db.log("reminder", f"Reminded you: {r['text'][:80]}", None, reminder_id=r["id"])
        sent += 1
    if sent:
        agent.bus.publish("reminders")
    return sent
