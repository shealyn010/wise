"""Fixed-time repeats shared by reminders and scheduled tasks: which days, which clock times, when next.

repeat is weekday digits (Mon=0, e.g. '01234'), 'cn-work' (China's official workdays, with make-up weekends) or
'cn-trade' (A-share trading days); times are 'HH:MM' in the user's time zone.
"""
from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta

from . import holidays
from .lang import say

MAX_TIMES = 12
SEARCH_DAYS = 60  # long enough for any holiday stretch
TIME_RE = re.compile(r"(\d{1,2})[:：](\d{2})")
ALL_DAYS, WEEKDAYS, WEEKENDS = "0123456", "01234", "56"
WORDS = {"daily": ALL_DAYS, "every day": ALL_DAYS, "everyday": ALL_DAYS, "每天": ALL_DAYS, "每日": ALL_DAYS,
         "weekdays": WEEKDAYS, "mon-fri": WEEKDAYS, "周一至周五": WEEKDAYS, "周一到周五": WEEKDAYS,
         "weekends": WEEKENDS, "周末": WEEKENDS,
         "workdays": holidays.CN_WORK, "working days": holidays.CN_WORK, "工作日": holidays.CN_WORK,
         "每个工作日": holidays.CN_WORK, "法定工作日": holidays.CN_WORK,
         "trading days": holidays.CN_TRADE, "开市日": holidays.CN_TRADE, "交易日": holidays.CN_TRADE,
         "a股开市日": holidays.CN_TRADE, "a股交易日": holidays.CN_TRADE, "股市开市日": holidays.CN_TRADE}
DAY_EN = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
DAY_ZH = "一二三四五六日"


def parse_repeat(repeat: str) -> str:
    """'daily' / 'weekdays' / 'workdays' / 'trading days' / 'mon,wed' / '每天' / '工作日' / '开市日' / '周一、周三'."""
    r = re.sub(r"\s+", " ", str(repeat or "")).strip().lower()
    if not r:
        return ""
    if r in WORDS or r in holidays.CN:
        return WORDS.get(r, r)
    days = set()
    for tok in filter(None, re.split(r"[,，、;；/ ]+", r)):
        tok = re.sub(r"^(?:每)?(?:周|星期|礼拜)", "", tok)
        if tok[:3] in DAY_EN:
            days.add(DAY_EN.index(tok[:3]))
        elif len(tok) == 1 and (tok in DAY_ZH or tok == "天"):
            days.add(6 if tok == "天" else DAY_ZH.index(tok))
        else:
            raise ValueError(f"unusable repeat {repeat!r}: use 'daily', 'weekdays', 'workdays', 'trading days', "
                             "'weekends' or days like 'mon,thu'")
    return "".join(str(d) for d in sorted(days))


def parse_times(when: str) -> list[str]:
    """'9:20, 10:30 / 13:30' -> ['09:20', '10:30', '13:30']: clock times only."""
    w = str(when or "")
    found = TIME_RE.findall(w)
    if not found or re.sub(r"[\s,，、;；/和及]+|\band\b", "", TIME_RE.sub("", w)):
        raise ValueError("a repeating schedule needs clock times, e.g. '9:20, 13:30'")
    out = set()
    for h, m in found:
        if int(h) > 23 or int(m) > 59:
            raise ValueError(f"unusable time {h}:{m}")
        out.add(f"{int(h):02d}:{m}")
    if len(out) > MAX_TIMES:
        raise ValueError(f"at most {MAX_TIMES} times a day")
    return sorted(out)


def day_ok(repeat: str, day: date, db=None) -> bool:
    if repeat == holidays.CN_WORK:
        return holidays.workday(db, day)
    if repeat == holidays.CN_TRADE:
        return holidays.trading_day(db, day)
    return str(day.weekday()) in repeat


def next_due(repeat: str, times: list[str], after: float, clock, db=None) -> float:
    """The first of `times` on an allowed day strictly after `after` (the user's wall clock)."""
    base = clock.local(after).date()
    for d in range(SEARCH_DAYS):
        day = base + timedelta(days=d)
        if not day_ok(repeat, day, db):
            continue
        for t in times:
            h, m = map(int, t.split(":"))
            ts = clock.stamp(datetime.combine(day, time(h, m)))
            if ts > after:
                return ts
    raise ValueError("no upcoming time")


def still_ok(db, repeat: str, due: float) -> bool:
    """Is the day of `due` still allowed? (Holiday data can arrive after `due` was worked out.)"""
    return day_ok(repeat, db.clock.local(due).date(), db)


def repeat_text(db, repeat: str) -> str:
    named = {ALL_DAYS: ("daily", "每天"), WEEKDAYS: ("Mon-Fri", "周一至周五"), WEEKENDS: ("weekends", "周末"),
             holidays.CN_WORK: ("workdays", "工作日"), holidays.CN_TRADE: ("trading days", "A股开市日")}
    if repeat in named:
        text = say(db, *named[repeat])
        if repeat in holidays.CN and not holidays.known(db, db.clock.local(db.clock.now()).year):
            text += say(db, " (holiday calendar not loaded yet: Mon-Fri for now)", "（节假日数据还没取到，暂按周一至周五）")
        return text
    return say(db, ",".join(DAY_EN[int(d)].title() for d in repeat), "、".join("周" + DAY_ZH[int(d)] for d in repeat))


def schedule_text(db, repeat: str, times: str) -> str:
    return f"{repeat_text(db, repeat)} {' / '.join(times.split(','))}"
