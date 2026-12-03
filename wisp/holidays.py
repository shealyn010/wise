"""China's public holidays and make-up workdays, for 'workdays' and 'A-share trading days' schedules.

The State Council publishes each year's schedule in the autumn; the community dataset holiday-cn turns it into JSON.
Wise fetches a year only when a reminder or task actually uses a China calendar, keeps it in the database, and never
sends anything about the user (a fixed GET of a public file). The JSON is parsed strictly: dates in that year, a
true/false flag and a short name, nothing else is kept. Without the data, schedules fall back to Monday-Friday.
"""
from __future__ import annotations

import re
from datetime import date

CN_WORK, CN_TRADE = "cn-work", "cn-trade"
CN = (CN_WORK, CN_TRADE)
URLS = ("https://cdn.jsdelivr.net/gh/NateScarlet/holiday-cn@master/{year}.json",
        "https://raw.githubusercontent.com/NateScarlet/holiday-cn/master/{year}.json")
RETRY = 6 * 3600  # seconds between attempts for a year that isn't available yet
MAX_BYTES = 200_000
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def lookup(db, day: date) -> bool | None:
    """True: a public holiday (day off); False: a make-up workday; None: an ordinary day or no data."""
    row = db.one("SELECT off FROM holidays WHERE date=?", (day.isoformat(),)) if db is not None else None
    return None if row is None else bool(row["off"])


def known(db, year: int) -> bool:
    return db is not None and bool(db.one("SELECT 1 FROM holiday_years WHERE year=? AND ok=1", (year,)))


def workday(db, day: date) -> bool:
    """China's official workdays: Monday-Friday except public holidays, plus make-up working weekends."""
    rec = lookup(db, day)
    return (not rec) if rec is not None else day.weekday() < 5


def trading_day(db, day: date) -> bool:
    """A-share trading days: Monday-Friday except public holidays (exchanges stay shut on make-up weekends)."""
    return day.weekday() < 5 and lookup(db, day) is not True


def parse(data, year: int) -> list[tuple[str, int, str]]:
    """holiday-cn JSON -> [(YYYY-MM-DD, off 0/1, name)]; raises ValueError on anything unexpected."""
    if not isinstance(data, dict) or data.get("year") != year or not isinstance(data.get("days"), list):
        raise ValueError("not a holiday-cn file for this year")
    out = []
    for d in data["days"]:
        if not isinstance(d, dict) or not isinstance(d.get("isOffDay"), bool):
            raise ValueError("bad day entry")
        ds, name = str(d.get("date", "")), str(d.get("name", ""))[:20]
        if not DATE_RE.match(ds) or date.fromisoformat(ds).year != year:
            raise ValueError(f"bad date {ds!r}")
        out.append((ds, int(d["isOffDay"]), name))
    if not out:
        raise ValueError("no days yet")
    return out


def store(db, year: int, days: list[tuple[str, int, str]]) -> None:
    db.execute("DELETE FROM holidays WHERE date LIKE ?", (f"{year}-%",))
    for ds, off, name in days:
        db.execute("INSERT OR REPLACE INTO holidays (date, off, name) VALUES (?, ?, ?)", (ds, off, name))
    db.execute("INSERT OR REPLACE INTO holiday_years (year, fetched, ok) VALUES (?, ?, 1)", (year, db.clock.now()))


def needed_years(db) -> list[int]:
    """Years a China-calendar schedule needs and that are missing (this year; next year from November)."""
    in_use = db.one("SELECT 1 FROM reminders WHERE status='pending' AND repeat IN (?, ?) LIMIT 1", CN) or \
        db.one("SELECT 1 FROM tasks WHERE enabled=1 AND repeat IN (?, ?) LIMIT 1", CN)
    if not in_use:
        return []
    today = db.clock.local(db.clock.now()).date()
    years = [today.year] + ([today.year + 1] if today.month >= 11 else [])
    now = db.clock.now()
    out = []
    for y in years:
        row = db.one("SELECT * FROM holiday_years WHERE year=?", (y,))
        if row is None or (not row["ok"] and now - row["fetched"] >= RETRY):
            out.append(y)
    return out


async def sync(db, fetch=None) -> list[int]:
    """Fetch the missing years. fetch(url) -> parsed JSON (tests pass their own); returns the years stored."""
    years = needed_years(db)
    if not years:
        return []
    if fetch is None:
        fetch = _http_json
    stored = []
    for y in years:
        days = None
        for url in URLS:
            try:
                days = parse(await fetch(url.format(year=y)), y)
                break
            except Exception:  # offline, not published yet, or a bad file: try the next source, then later
                continue
        if days:
            store(db, y, days)
            db.log("holidays", f"Got China's {y} holiday calendar ({len(days)} days)", None)
            stored.append(y)
        else:
            db.execute("INSERT OR REPLACE INTO holiday_years (year, fetched, ok) VALUES (?, ?, 0)", (y, db.clock.now()))
    return stored


async def _http_json(url: str):
    import httpx
    async with httpx.AsyncClient(timeout=15, follow_redirects=True) as client:
        r = await client.get(url)
        r.raise_for_status()
        if len(r.content) > MAX_BYTES:
            raise ValueError("too large")
        return r.json()
