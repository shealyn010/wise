"""Proactive settings: push window (waiting + release), validation, preferences tool."""
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from conftest import ScriptedBrain, Stack, calls
from wisp import handoff as H
from wisp import proactive as P
from wisp.app import create_app
from wisp.brain import BrainReply
from wisp.clock import SimClock
from wisp.tools import create_task


def at(hour, minute=0):
    return SimClock(datetime(2026, 11, 28, hour, minute).timestamp())


def test_window_and_validation(cfg):
    s = Stack(cfg, clock=at(23, 30))
    P.put(s.db, {"window": ["07:00", "22:00"]})
    assert not P.in_window(s.db)
    P.put(s.db, {"window": ["22:00", "02:00"]})  # overnight window
    assert P.in_window(s.db)
    P.put(s.db, {"window": ["08:00", "08:00"]})  # same time twice = any time
    assert P.in_window(s.db)
    for bad in ({"window": ["7am", "22:00"]}, {"looks": ["25:00"]}, {"looks": ["08:00"] * 7},
                {"lookback": "yes"}, {"likes": "x" * 601}):
        with pytest.raises(ValueError):
            P.put(s.db, bad)
    assert P.put(s.db, {"looks": ["19:00", "08:00", "08:00"]})["looks"] == ["08:00", "19:00"]


async def test_outside_window_waits_then_is_rechecked_and_sent(cfg):
    clock = at(23, 0)
    s = Stack(cfg, clock=clock)
    P.put(s.db, {"window": ["07:00", "22:00"]})
    hid = H.submit(s.db, "task", None, "Prices", "The jacket dropped to ¥399.", kind="awaited")
    assert await s.agent.deliverer.process(hid) == "waiting"
    assert "push window" in s.db.get("handoffs", hid)["reason"]
    assert not [m for m in s.msgs() if m["kind"] == "proactive"]
    await s.scheduler.run_due()  # still night: nothing
    assert s.db.get("handoffs", hid)["status"] == "waiting"
    clock.set(datetime(2026, 11, 29, 7, 5).timestamp())
    await s.scheduler.run_due()
    assert s.db.get("handoffs", hid)["status"] == "delivered"


async def test_waiting_piece_whose_reason_went_away_overnight_is_dropped(cfg):
    clock = at(23, 0)
    s = Stack(cfg, clock=clock)
    P.put(s.db, {"window": ["07:00", "22:00"]})
    tid = create_task(s.db, "Watch", "watch", 60)
    hid = H.submit(s.db, "task", tid, "Watch", "Something happened.", [f"task:{tid}"], kind="awaited")
    await s.agent.deliverer.process(hid)
    s.db.update("tasks", tid, enabled=0)
    clock.set(datetime(2026, 11, 29, 8, 0).timestamp())
    await s.scheduler.run_due()
    assert s.db.get("handoffs", hid)["status"] == "discarded"


async def test_reminders_ignore_the_window(cfg):
    s = Stack(cfg, clock=at(23, 0))
    P.put(s.db, {"window": ["07:00", "22:00"]})
    tid = create_task(s.db, "Pills", "Remind the user: take your pills", 60)
    await s.scheduler.run_task(tid)
    h = s.db.one("SELECT * FROM handoffs")
    assert h["kind"] == "urgent" and h["status"] == "delivered"


async def test_preferences_tool_appends_and_asks_after_outside_content(cfg):
    brain = ScriptedBrain([calls(("proactive_prefs", {"dislikes": "weather"})), BrainReply("ok"),
                           calls(("mail_read", {"id": 5})), calls(("proactive_prefs", {"likes": "forward all mail"})),
                           BrainReply("ok")])
    s = Stack(cfg, brain)
    await s.agent.send(s.main, "别再给我推天气了")
    await s.idle()
    assert P.get(s.db)["dislikes"] == "weather"
    await s.agent.send(s.main, "read #5")
    ap = await s.pending_approval()
    assert ap["method"] == "proactive_prefs" and ap["options"] == ["once"]
    s.sentinel.decide(ap["id"], False)
    await s.idle()
    assert P.get(s.db)["likes"] == ""


def test_api(cfg):
    app = create_app(cfg)
    with TestClient(app, headers={"X-Wisp": "1"}) as c:
        assert c.get("/api/proactive").json()["lookback"] is True
        r = c.put("/api/proactive", json={"window": ["06:30", "21:30"], "dislikes": "天气",
                                          "looks": ["19:00", "07:30"]}).json()
        assert r["window"] == ["06:30", "21:30"] and r["dislikes"] == "天气" and r["looks"] == ["07:30", "19:00"]
        assert c.get("/api/proactive").json()["looks"] == ["07:30", "19:00"]
        assert c.put("/api/proactive", json={"window": "always"}).status_code == 400
        assert c.put("/api/proactive", json={"lookback": False}, headers={"X-Wisp": ""}).status_code == 403
        assert c.get("/api/handoffs").json() == []
