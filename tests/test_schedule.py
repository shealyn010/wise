"""Fixed-time schedules: China's holiday calendar (workdays / A-share trading days) and tasks at clock times."""
from datetime import datetime

import pytest

from wisp import holidays, reminders, repeat
from wisp.tools import RunContext, create_task

CAL_2026 = {"year": 2026, "days": [
    {"name": "国庆节", "date": "2026-10-01", "isOffDay": True},
    {"name": "国庆节", "date": "2026-10-02", "isOffDay": True},
    {"name": "国庆节", "date": "2026-10-05", "isOffDay": True},
    {"name": "国庆节", "date": "2026-10-10", "isOffDay": False},  # make-up working Saturday
]}


def at(db, *args):
    return db.clock.stamp(datetime(*args))


def day(db, ts):
    return db.clock.local(ts).strftime("%Y-%m-%d %H:%M")


@pytest.fixture
def cal(stack):
    holidays.store(stack.db, 2026, holidays.parse(CAL_2026, 2026))
    return stack


def test_parse_is_strict():
    assert holidays.parse(CAL_2026, 2026)[0] == ("2026-10-01", 1, "国庆节")
    for bad, year in [(CAL_2026, 2027), ({"year": 2026, "days": []}, 2026), ([], 2026),
                      ({"year": 2026, "days": [{"date": "2025-10-01", "isOffDay": True}]}, 2026),
                      ({"year": 2026, "days": [{"date": "2026-10-01", "isOffDay": "yes"}]}, 2026),
                      ({"year": 2026, "days": [{"date": "x; DROP", "isOffDay": True}]}, 2026)]:
        with pytest.raises(ValueError):
            holidays.parse(bad, year)


def test_workday_and_trading_day(cal):
    db = cal.db
    d = lambda s: datetime.fromisoformat(s).date()
    assert not holidays.workday(db, d("2026-10-01")) and not holidays.trading_day(db, d("2026-10-01"))
    assert holidays.workday(db, d("2026-10-10"))  # make-up Saturday: a workday...
    assert not holidays.trading_day(db, d("2026-10-10"))  # ...but the exchanges stay shut
    assert holidays.workday(db, d("2026-10-08")) and holidays.trading_day(db, d("2026-10-08"))
    assert not holidays.workday(db, d("2026-10-11"))


def test_next_due_skips_holidays(cal):
    db = cal.db
    sep30 = at(db, 2026, 9, 30, 10, 0)
    assert day(db, repeat.next_due("cn-trade", ["09:20"], sep30, db.clock, db)) == "2026-10-06 09:20"
    assert day(db, repeat.next_due("01234", ["09:20"], sep30, db.clock, db)) == "2026-10-01 09:20"
    oct9 = at(db, 2026, 10, 9, 10, 0)
    assert day(db, repeat.next_due("cn-work", ["09:20"], oct9, db.clock, db)) == "2026-10-10 09:20"
    assert day(db, repeat.next_due("cn-trade", ["09:20"], oct9, db.clock, db)) == "2026-10-12 09:20"


def test_without_data_falls_back_to_mon_fri_and_says_so(stack):
    db = stack.db
    assert day(db, repeat.next_due("cn-trade", ["09:20"], at(db, 2026, 9, 30, 10, 0), db.clock, db)) == \
        "2026-10-01 09:20"
    assert "Mon-Fri" in repeat.repeat_text(db, "cn-work") or "周一至周五" in repeat.repeat_text(db, "cn-work")


async def test_sync_only_when_a_schedule_needs_it(stack):
    db = stack.db
    asked = []

    async def fetch(url):
        asked.append(url)
        year = int(url.rsplit("/", 1)[1].split(".")[0])
        if year == CAL_2026["year"]:
            return CAL_2026
        raise OSError("not published")

    assert await holidays.sync(db, fetch) == [] and not asked  # nothing uses the China calendar
    reminders.create(db, "看盘", "9:20", "开市日")
    years = holidays.needed_years(db)
    assert years
    stored = await holidays.sync(db, fetch)
    assert stored == [y for y in years if y == 2026]
    assert all("NateScarlet/holiday-cn" in u for u in asked)
    assert holidays.needed_years(db) == []  # a failed year is retried later, not every tick


async def test_reminder_on_a_holiday_learned_later_is_skipped(cal):
    db = cal.db
    r = reminders.create(db, "看盘", "9:20", "trading days")[0]
    holiday = at(db, 2026, 10, 1, 9, 20)
    db.update("reminders", r["id"], due=holiday)  # worked out before the calendar arrived
    assert await reminders.fire_due(cal.agent, holiday + 1) == 0
    assert db.get("reminders", r["id"])["due"] > holiday


def test_task_at_fixed_times(cal):
    db = cal.db
    tid = create_task(db, "邮件摘要", "Summarise new mail", None, at="8:00", repeat="workdays")
    t = db.get("tasks", tid)
    assert t["repeat"] == "cn-work" and t["times"] == "08:00"
    assert db.clock.local(t["next_run"]).strftime("%H:%M") == "08:00"
    nxt = cal.scheduler.next_run(t)
    assert nxt > db.clock.now() and db.clock.local(nxt).strftime("%H:%M") == "08:00"
    daily = db.get("tasks", create_task(db, "x", "y", None, at="18:30"))
    assert daily["repeat"] == "0123456"
    with pytest.raises(ValueError):
        create_task(db, "x", "y", None, at="soon")


def test_interval_tasks_unchanged(stack):
    t = stack.db.get("tasks", create_task(stack.db, "x", "y", 30))
    assert t["repeat"] == "" and abs(stack.scheduler.next_run(t) - stack.db.clock.now() - 1800) < 5


def test_fixed_task_on_a_holiday_moves_on_unrun_unless_woken(cal):
    db = cal.db
    tid = create_task(db, "x", "y", None, at="8:00", repeat="trading days")
    db.update("tasks", tid, next_run=at(db, 2026, 10, 1, 8, 0))
    assert cal.scheduler._skip_holiday(db.get("tasks", tid))
    assert db.get("tasks", tid)["next_run"] > at(db, 2026, 10, 1, 8, 0)
    db.update("tasks", tid, next_run=at(db, 2026, 10, 1, 8, 0), wake_reason="new email #3")
    assert not cal.scheduler._skip_holiday(db.get("tasks", tid))


async def test_task_schedule_tool_takes_clock_times(stack):
    ctx = RunContext(stack.db, stack.bus, stack.sentinel, stack.cfg.workspace, "r", stack.main)
    tool = stack.agent.tools["task_schedule"]
    args = {"title": "早报", "instruction": "Summarise today's mail and calendar", "at": "8:00", "repeat": "weekdays"}
    assert tool.validate(args) is None
    assert "at 8:00 (weekdays)" in tool.action(ctx, args).purpose
    out = await tool.handler(ctx, args)
    assert "08:00" in out and "every" not in out
    assert "08:00" in await stack.agent.tools["task_list"].handler(ctx, {})
    assert tool.validate({"title": "x", "instruction": "y"})  # neither an interval nor times


def test_api_shows_task_schedule(cfg):
    from fastapi.testclient import TestClient
    from wisp.app import create_app
    app = create_app(cfg)
    with TestClient(app, headers={"X-Wisp": "1"}) as c:
        create_task(app.state.db, "早报", "y", None, at="8:00", repeat="mon,wed")
        t = c.get("/api/tasks").json()[0]
        assert "08:00" in t["when"] and t["repeat"] == "02"
        tid = t["id"]
        c.patch(f"/api/tasks/{tid}", json={"interval_minutes": 60})
        assert c.get("/api/tasks").json()[0]["repeat"] == ""  # an interval set by hand replaces the clock times
