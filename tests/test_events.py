"""P3: connector events (new email) wake subscribed goals and tasks, debounced, via the normal pipeline."""
import asyncio
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from conftest import ScriptedBrain, Stack, calls
from wisp import connectors as C
from wisp.app import create_app
from wisp.brain import BrainReply
from wisp.clock import SimClock
from wisp.config import Config
from wisp.tools import add_subscription, create_goal, create_task

START = datetime(2030, 5, 6, 9, 0).timestamp()


@pytest.fixture
def clock():
    return SimClock(START)


def sleeping_goal(s, title="Plan the offsite", steps=("Book the venue", "Send invites")):
    gid = create_goal(s.db, title, list(steps))
    s.db.update("goals", gid, autopilot=1, next_wake_at=s.db.clock.now() + 7 * 86400)
    return gid


def runs(s, gid):
    return s.db.all("SELECT * FROM goal_runs WHERE goal_id=? ORDER BY id", (gid,))


async def test_delivered_email_wakes_goal_on_next_tick(cfg, clock):
    """Acceptance: Settings → 'Deliver a new email' with a matching email wakes the goal on the next tick."""
    app = create_app(cfg, clock=clock)
    s = app.state
    gid = create_goal(s.db, "Plan the offsite", ["Book the venue", "Send invites"])
    s.db.update("goals", gid, autopilot=1, next_wake_at=clock.now() + 7 * 86400)
    add_subscription(s.db, "goal", gid, sender="dana@")
    s.db.execute("UPDATE connections SET connected=1 WHERE id='mail'")
    with TestClient(app, headers={"X-Wisp": "1"}) as c:
        mail = c.post("/api/dev/incoming-mail", json={"sender": "dana@teammail.example",
                                                      "subject": "Venue options", "body": "Two places look good."}).json()
    assert await s.scheduler.run_due() == 1
    run = runs(s, gid)[0]
    assert run["trigger"] == "event" and run["started"] == clock.now()
    tools = [r["summary"] for r in s.db.all("SELECT summary FROM activity WHERE kind='tool' ORDER BY id")]
    assert f"Reading an email: #{mail['id']}" in tools  # DemoBrain reads the email that woke it
    g = s.db.get("goals", gid)
    assert g["wake_reason"] == "" and g["next_wake_at"] > clock.now()  # consumed; it rescheduled itself
    assert s.db.one("SELECT processed FROM domain_events")["processed"] == 1


async def test_unrelated_email_does_not_wake(cfg, clock):
    s = Stack(cfg, clock=clock)
    gid = sleeping_goal(s)
    add_subscription(s.db, "goal", gid, sender="dana@", keywords=["venue"])
    C.mail_receive(s.db, "dana@teammail.example", "Lunch?", "Are you free?")  # sender ok, no keyword
    C.mail_receive(s.db, "spam@ads.example", "Venue deals!!", "venue venue")  # keyword ok, wrong sender
    assert await s.scheduler.run_due() == 0
    assert not runs(s, gid)


async def test_keyword_only_subscription_matches_body(cfg, clock):
    s = Stack(cfg, clock=clock)
    gid = sleeping_goal(s)
    add_subscription(s.db, "goal", gid, keywords="passport, visa")
    C.mail_receive(s.db, "gov@service.example", "Update", "Your PASSPORT is ready for pickup.")
    assert await s.scheduler.run_due() == 1


async def test_burst_of_emails_wakes_once(cfg, clock):
    s = Stack(cfg, clock=clock)
    gid = sleeping_goal(s)
    add_subscription(s.db, "goal", gid, sender="dana@", debounce_minutes=30)
    for i in range(3):
        C.mail_receive(s.db, "dana@teammail.example", f"Re: offsite {i}", "…")
    assert await s.scheduler.run_due() == 1
    assert await s.scheduler.run_due() == 0
    assert len(runs(s, gid)) == 1


async def test_debounce_window_delays_the_next_wake(cfg, clock):
    s = Stack(cfg, clock=clock)
    gid = sleeping_goal(s)
    sid = add_subscription(s.db, "goal", gid, sender="dana@", debounce_minutes=30)
    C.mail_receive(s.db, "dana@teammail.example", "one", "…")
    await s.scheduler.run_due()
    clock.advance(minutes=10)
    C.mail_receive(s.db, "dana@teammail.example", "two", "…")
    assert await s.scheduler.run_due() == 0  # inside the window: not now…
    assert s.db.get("goals", gid)["next_wake_at"] == START + 30 * 60  # …but at the end of it
    clock.advance(minutes=20)
    assert await s.scheduler.run_due() == 1
    assert s.db.get("subscriptions", sid)["last_fired"] == START + 30 * 60


async def test_only_active_autopilot_goals_are_woken(cfg, clock):
    s = Stack(cfg, clock=clock)
    off = create_goal(s.db, "No autopilot", ["a"])
    waiting = sleeping_goal(s, "Waiting")
    s.db.update("goals", waiting, run_state="waiting_user")
    for gid in (off, waiting):
        add_subscription(s.db, "goal", gid)
    C.mail_receive(s.db, "anyone@x.example", "hi", "hi")
    assert await s.scheduler.run_due() == 0


async def test_event_run_uses_the_same_sentinel_pipeline(clock, tmp_path):
    cfg = Config(data_dir=tmp_path, scheduler_enabled=False)
    brain = ScriptedBrain([calls(("web_fetch", {"url": "https://shop.example/price"})), BrainReply("done")])
    s = Stack(cfg, brain, clock=clock)
    gid = sleeping_goal(s)
    add_subscription(s.db, "goal", gid)
    C.mail_receive(s.db, "shop@store.example", "Price drop", "…")
    job = asyncio.create_task(s.scheduler.run_due())
    approval = await s.pending_approval()  # tainted goal run: egress asks, exactly as for a scheduled run
    assert approval["goal_id"] == gid and "private data" in approval["reason"]
    s.sentinel.decide(approval["id"], False)
    await job
    system = brain.seen[0][0]["content"]
    assert "Woken early by: new email #" in system and "matched subscription" in system
    assert "Price drop" not in system  # the email itself is only seen via mail_read (labelled untrusted)


async def test_task_subscription_runs_task_early_with_reason(cfg, clock):
    brain = ScriptedBrain([BrainReply("Checked: 1 new email")])
    s = Stack(cfg, brain, clock=clock)
    tid = create_task(s.db, "Watch inbox", "Check the inbox and report what's new.", 1440)
    add_subscription(s.db, "task", tid, sender="boss@")
    C.mail_receive(s.db, "boss@work.example", "Urgent", "…")
    assert await s.scheduler.run_due() == 1
    assert "## Why you're running now\nWoken early: new email #" in brain.seen[0][0]["content"]
    assert s.db.get("tasks", tid)["wake_reason"] == ""
    assert s.db.get("tasks", tid)["next_run"] == clock.now() + 86400


async def test_goal_subscribe_tool_rules(cfg, clock):
    brain = ScriptedBrain([
        calls(("goal_subscribe", {"goal_id": 1, "sender": "dana@"})), BrainReply("ok"),   # clean chat: allowed
        calls(("mail_read", {"id": 5})), calls(("goal_subscribe", {"goal_id": 1, "keywords": ["x"]})),
        BrainReply("ok"),                                                                 # after outside content
    ])
    s = Stack(cfg, brain, clock=clock)
    gid = create_goal(s.db, "G", ["a"])
    assert gid == 1
    await s.agent.send(s.main, "wake goal 1 on Dana's emails")
    await s.idle()
    assert s.db.one("SELECT COUNT(*) n FROM subscriptions")["n"] == 1
    await s.agent.send(s.main, "read that email and subscribe")
    approval = await s.pending_approval()
    assert approval["method"] == "goal_subscribe" and "outside content" in approval["reason"]
    s.sentinel.decide(approval["id"], False)
    await s.idle()
    assert s.db.one("SELECT COUNT(*) n FROM subscriptions")["n"] == 1


async def test_goal_run_cannot_subscribe(cfg, clock):
    brain = ScriptedBrain([calls(("goal_subscribe", {"goal_id": 1}), ("goal_schedule_wake", {"when": "+1d"})),
                           BrainReply("ok")])
    s = Stack(cfg, brain, clock=clock)
    gid = create_goal(s.db, "G", ["a"])
    s.db.update("goals", gid, autopilot=1, next_wake_at=clock.now())
    await s.scheduler.run_due()
    result = [m["content"] for m in brain.seen[1] if m["role"] == "tool"][0]
    assert result.startswith("DENIED: a goal run can't change goal settings")


def test_subscription_api(cfg, clock):
    app = create_app(cfg, clock=clock)
    db = app.state.db
    with TestClient(app, headers={"X-Wisp": "1"}) as c:
        gid = c.post("/api/goals", json={"title": "G", "steps": ["a"]}).json()["id"]
        sub = c.post(f"/api/goals/{gid}/subscriptions", json={"sender": "Dana@", "keywords": "venue, date",
                                                              "debounce_minutes": 10}).json()
        assert (sub["match_sender"], sub["match_keywords"], sub["debounce_seconds"]) == ("dana@", "venue,date", 600)
        assert c.get("/api/goals").json()[0]["subscriptions"][0]["id"] == sub["id"]
        step = db.one("SELECT id FROM goals WHERE parent_id=?", (gid,))["id"]
        assert c.post(f"/api/goals/{step}/subscriptions", json={}).status_code == 400
        assert c.post(f"/api/goals/{gid}/subscriptions", json={"keywords": [1]}).status_code == 400
        tid = c.post("/api/tasks", json={"title": "T", "instruction": "x", "interval_minutes": 60}).json()["id"]
        assert c.post(f"/api/tasks/{tid}/subscriptions", json={"sender": "a@"}).status_code == 200
        assert c.delete(f"/api/subscriptions/{sub['id']}").status_code == 200
        c.post(f"/api/goals/{gid}/subscriptions", json={})
        c.delete(f"/api/goals/{gid}")
        c.delete(f"/api/tasks/{tid}")
    assert db.one("SELECT COUNT(*) n FROM subscriptions")["n"] == 0
