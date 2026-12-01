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
