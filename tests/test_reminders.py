"""One-time reminders: parsing in the user's time zone, firing exactly once without a model run, labels, tools."""
from datetime import datetime

import pytest

from conftest import ScriptedBrain, Stack, calls
from wisp import reminders
from wisp.brain import BrainReply, DemoBrain
from wisp.clock import Clock, resolve_tz


class FixedClock(Clock):
    def __init__(self, t, tz=None):
        self.t, self.tz = t, tz

    def now(self):
        return self.t


SH = resolve_tz("Asia/Shanghai")  # the project's own resolver: Windows has no tzdata
T0 = datetime(2026, 12, 1, 18, 0, tzinfo=SH).timestamp()  # 18:00 in Shanghai


@pytest.mark.parametrize("when, expected", [
    ("+10m", "2026-12-01 18:10"), ("2h", "2026-12-01 20:00"), ("10分钟", "2026-12-01 18:10"),
    ("18:30", "2026-12-01 18:30"), ("17:30", "2026-12-02 17:30"),  # already past today -> tomorrow
    ("tomorrow 8:00", "2026-12-02 08:00"), ("明天 8:00", "2026-12-02 08:00"),
    ("2026-12-05 09:15", "2026-12-05 09:15"), ("2026-12-05T09:15", "2026-12-05 09:15"),
])
def test_parse_uses_the_users_time_zone(when, expected):
    clock = FixedClock(T0, SH)
    due = reminders.parse(when, T0, clock)
    assert datetime.fromtimestamp(due, SH).strftime("%Y-%m-%d %H:%M") == expected


@pytest.mark.parametrize("when", ["soon", "25:00", "", "yesterday"])
def test_parse_rejects_unusable_times(when):
    with pytest.raises(ValueError):
        reminders.parse(when, T0, FixedClock(T0, SH))


def test_add_validates(stack):
    with pytest.raises(ValueError):
        reminders.add(stack.db, "", "+5m")
    with pytest.raises(ValueError):
        reminders.add(stack.db, "x" * 201, "+5m")
    with pytest.raises(ValueError):
        reminders.add(stack.db, "x", "2000-01-01 08:00")
    with pytest.raises(ValueError):
        reminders.add(stack.db, "x", "+400d")


async def test_fires_once_as_written_without_a_model_run(stack):
    brain_calls = []
    stack.agent.brain = type("B", (), {"complete": lambda *a, **k: brain_calls.append(1)})()
    r = reminders.add(stack.db, "站起来喝杯水", "+2m")
    now = stack.db.clock.now()
    assert await reminders.fire_due(stack.agent, now) == 0  # not due yet
    assert await reminders.fire_due(stack.agent, now + 121) == 1
    assert await reminders.fire_due(stack.agent, now + 200) == 0  # never twice
    msg = stack.msgs()[-1]
    assert msg["kind"] == "proactive" and msg["meta"]["origin"] == "reminder"
    assert msg["content"].endswith("站起来喝杯水") and "⏰" in msg["content"] and len(msg["content"]) < 40
    assert not brain_calls
    assert stack.db.get("reminders", r["id"])["status"] == "sent"


async def test_late_reminder_says_when_it_was_due(stack):
    reminders.add(stack.db, "drink water", "+1m")
    await reminders.fire_due(stack.agent, stack.db.clock.now() + 3600)
    assert "(due " in stack.msgs()[-1]["content"]


async def test_cancelled_reminder_never_fires(stack):
    r = reminders.add(stack.db, "x", "+1m")
    assert reminders.cancel(stack.db, r["id"]) and not reminders.cancel(stack.db, r["id"])
    assert await reminders.fire_due(stack.agent, stack.db.clock.now() + 120) == 0


async def test_untrusted_label_carries_into_main(stack):
    reminders.add(stack.db, "x", "+1m", untrusted=True)
    stack.db.update("threads", stack.main, untrusted=0)
    await reminders.fire_due(stack.agent, stack.db.clock.now() + 120)
    assert stack.msgs()[-1]["untrusted"] == 1 and stack.db.get("threads", stack.main)["untrusted"] == 1


async def test_scheduler_fires_due_reminders(stack):
    reminders.add(stack.db, "stretch", "+1m")
    await stack.scheduler.run_due(now=stack.db.clock.now() + 61)
    assert stack.msgs()[-1]["content"].endswith("stretch")


async def test_remind_tool_and_list_and_cancel(cfg):
    brain = ScriptedBrain([calls(("remind", {"text": "喝水", "when": "+5m"})), BrainReply("ok"),
                           calls(("reminder_list", {})), BrainReply("ok"),
                           calls(("reminder_cancel", {"id": 1})), BrainReply("ok")])
    s = Stack(cfg, brain=brain)
    await s.agent.send(s.main, "5 分钟后提醒我喝水")
    await s.idle()
    assert s.db.get("reminders", 1)["status"] == "pending"
    await s.agent.send(s.main, "有哪些提醒")
    await s.idle()
    assert "喝水" in [m for m in brain.seen[-1] if m["role"] == "tool"][-1]["content"]
    await s.agent.send(s.main, "取消")
    await s.idle()
    assert s.db.get("reminders", 1)["status"] == "cancelled"


def test_remind_after_outside_content_asks_once(stack):
    from wisp.tools import RunContext
    ctx = RunContext(stack.db, stack.bus, stack.sentinel, stack.cfg.workspace, "r", stack.main, untrusted_seen=True)
    d = stack.sentinel.evaluate(stack.agent.tools["remind"].action(ctx, {"text": "x", "when": "+5m"}))
    assert d.verdict == "ask" and d.options == ["once"]
    ctx2 = RunContext(stack.db, stack.bus, stack.sentinel, stack.cfg.workspace, "r2", stack.main)
    assert stack.sentinel.evaluate(stack.agent.tools["remind"].action(ctx2, {"text": "x", "when": "+5m"})).verdict == "allow"


@pytest.mark.parametrize("ask, what", [("remind me in 2 minutes to drink water", "drink water"),
                                       ("两分钟后提醒我站起来喝杯水", "站起来喝杯水")])
async def test_demo_brain_sets_a_one_time_reminder(cfg, ask, what):
    s = Stack(cfg, brain=DemoBrain())
    await s.agent.send(s.main, ask)
    await s.idle()
    r = s.db.get("reminders", 1)
    assert r and r["text"] == what and r["status"] == "pending"
    assert not s.db.all("SELECT * FROM tasks WHERE title LIKE '%water%' OR title LIKE '%喝水%'")


def test_api_lists_and_cancels(cfg):
    from fastapi.testclient import TestClient
    from wisp.app import create_app
    app = create_app(cfg)
    with TestClient(app, headers={"X-Wisp": "1"}) as c:
        reminders.add(app.state.db, "喝水", "+5m")
        rows = c.get("/api/reminders").json()
        assert rows[0]["text"] == "喝水" and rows[0]["when"]
        assert c.delete(f"/api/reminders/{rows[0]['id']}").json()["ok"]
        assert c.get("/api/reminders").json() == []
        assert c.delete(f"/api/reminders/{rows[0]['id']}").status_code == 404


# -- repeating reminders: one row, one approval, moves on to the next time after each push ------------------------
@pytest.mark.parametrize("repeat, days", [("weekdays", "01234"), ("工作日", "cn-work"), ("开市日", "cn-trade"), ("周一至周五", "01234"), ("每天", "0123456"),
                                          ("weekends", "56"), ("mon, thu", "03"), ("周一、周三", "02"), ("", "")])
def test_parse_repeat(repeat, days):
    assert reminders.parse_repeat(repeat) == days


@pytest.mark.parametrize("bad", ["sometimes", "周八"])
def test_parse_repeat_rejects(bad):
    with pytest.raises(ValueError):
        reminders.parse_repeat(bad)


def test_parse_times():
    assert reminders.parse_times("14:20, 9:20、10:30 / 13:30") == ["09:20", "10:30", "13:30", "14:20"]
    for bad in ("+10m", "tomorrow 8:00", "9:20 and soon", "25:00"):
        with pytest.raises(ValueError):
            reminders.parse_times(bad)


def test_next_due_walks_weekdays_and_times():
    clock = FixedClock(T0, SH)  # 2026-12-01 is a Tuesday, 18:00
    at = lambda ts: datetime.fromtimestamp(ts, SH).strftime("%a %H:%M")
    times = ["09:20", "14:20"]
    assert at(reminders.next_due("01234", times, T0, clock)) == "Wed 09:20"
    fri_1420 = datetime(2026, 12, 4, 14, 20, tzinfo=SH).timestamp()
    assert at(reminders.next_due("01234", times, fri_1420, clock)) == "Mon 09:20"  # skips the weekend
    assert at(reminders.next_due("01234", times, fri_1420 - 60, clock)) == "Fri 14:20"


async def test_repeating_reminder_fires_each_time_and_stays(stack):
    rows = reminders.create(stack.db, "看看盘面", "9:20, 14:20", "daily")
    assert len(rows) == 1 and rows[0]["repeat"] == "0123456" and rows[0]["times"] == "09:20,14:20"
    r = rows[0]
    assert await reminders.fire_due(stack.agent, r["due"]) == 1
    after = stack.db.get("reminders", r["id"])
    assert after["status"] == "pending" and after["due"] > r["due"]
    assert await reminders.fire_due(stack.agent, r["due"] + 1) == 0  # not twice for the same time
    assert await reminders.fire_due(stack.agent, after["due"]) == 1
    assert stack.msgs()[-1]["content"].endswith("看看盘面")
    assert "（下次" in reminders.describe(stack.db, stack.db.get("reminders", r["id"])) or \
        "(next" in reminders.describe(stack.db, stack.db.get("reminders", r["id"]))


async def test_repeating_reminder_after_days_closed_sends_one_late_push(stack):
    r = reminders.create(stack.db, "x", "9:20", "daily")[0]
    assert await reminders.fire_due(stack.agent, r["due"] + 3 * 86400) == 1  # not a backlog of three
    assert "(due " in stack.msgs()[-1]["content"] or "原定" in stack.msgs()[-1]["content"]
    assert stack.db.get("reminders", r["id"])["due"] > r["due"] + 3 * 86400


def test_one_time_reminders_at_several_times_in_one_call(stack):
    rows = reminders.create(stack.db, "x", "+10m, +20m")
    assert len(rows) == 2 and all(not r["repeat"] for r in rows)
    with pytest.raises(ValueError):  # all or nothing
        reminders.create(stack.db, "x", "+10m, soon")
    assert len(reminders.pending(stack.db)) == 2


async def test_weekday_schedule_is_one_tool_call_and_one_approval_after_outside_content(stack):
    """The A-share case: four times every weekday = one call; after outside content it asks once, not 28 times."""
    from wisp.tools import RunContext
    args = {"text": "看盘", "when": "9:20, 10:30, 13:30, 14:20", "repeat": "weekdays"}
    ctx = RunContext(stack.db, stack.bus, stack.sentinel, stack.cfg.workspace, "r", stack.main, untrusted_seen=True)
    action = stack.agent.tools["remind"].action(ctx, args)
    d = stack.sentinel.evaluate(action)
    assert d.verdict == "ask" and d.options == ["once"]  # the taint rule still holds
    assert "weekdays" in action.purpose
    out = await stack.agent.tools["remind"].handler(ctx, args)
    assert out.count("Reminder #") == 1 and len(reminders.pending(stack.db)) == 1
    assert reminders.pending(stack.db)[0]["untrusted"] == 1


async def test_cancel_several_reminders_in_one_call(cfg):
    brain = ScriptedBrain([calls(("reminder_cancel", {"ids": [1, 2, 3]})), BrainReply("ok")])
    s = Stack(cfg, brain=brain)
    for _ in range(3):
        reminders.add(s.db, "x", "+5m")
    await s.agent.send(s.main, "全部取消")
    await s.idle()
    assert not reminders.pending(s.db)


def test_api_describes_repeating_reminders(cfg):
    from fastapi.testclient import TestClient
    from wisp.app import create_app
    app = create_app(cfg)
    with TestClient(app, headers={"X-Wisp": "1"}) as c:
        reminders.create(app.state.db, "看盘", "9:20, 14:20", "mon,tue,wed,thu,fri")
        when = c.get("/api/reminders").json()[0]["when"]
        assert "09:20 / 14:20" in when and ("Mon-Fri" in when or "周一至周五" in when)


def test_memory_and_settled_decisions_rules_are_in_the_prompt(stack):
    prompt = " ".join(stack.agent.system_prompt().split())
    assert "pause this, skip that, not now" in prompt and "don't suggest it again" in prompt
    from wisp import lookback
    assert "Don't make lasting changes the user didn't ask for" in " ".join(lookback.GUIDE.split())
