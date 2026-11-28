"""P0: an injectable clock. Fast-forwarding simulated time moves due tasks, grant expiry, card validity,
prompt dates and timestamps together."""
from datetime import datetime, timedelta

import pytest

from conftest import Stack
from wisp import connectors as C
from wisp.app import create_app
from wisp.clock import RealClock, SimClock
from wisp.sentinel import Action
from wisp.tools import create_task

START = datetime(2030, 1, 2, 8, 30).timestamp()  # a Wednesday, far from the real "now"


@pytest.fixture
def clock():
    return SimClock(START)


@pytest.fixture
def sim(cfg, clock):
    return Stack(cfg, clock=clock)


def test_sim_clock_moves_only_forward():
    c = SimClock(100)
    assert c.now() == 100
    assert c.advance(days=1, hours=2, minutes=3, seconds=4) == 100 + 86400 + 7200 + 180 + 4
    with pytest.raises(ValueError):
        c.advance(-1)
    assert isinstance(RealClock().now(), float)


async def test_scheduler_runs_tasks_by_simulated_time(sim, clock):
    tid = create_task(sim.db, "Daily stretch", "Remind the user: stretch", 1440)
    assert await sim.scheduler.run_due() == 0
    clock.advance(hours=23, minutes=59)
    assert await sim.scheduler.run_due() == 0
    clock.advance(minutes=1)
    assert await sim.scheduler.run_due() == 1
    run = sim.db.one("SELECT * FROM task_runs WHERE task_id=?", (tid,))
    assert run["started"] == clock.now() and run["status"] == "done"
    assert sim.db.get("tasks", tid)["next_run"] == clock.now() + 86400
    clock.advance(days=3)  # missed days run once, not three times
    assert await sim.scheduler.run_due() == 1
    assert await sim.scheduler.run_due() == 0


def test_hour_grant_expires_in_simulated_time(sim, clock):
    act = Action("mail", "send", "write", target="dana@teammail.example")
    assert sim.sentinel.evaluate(act).verdict == "ask"
    sim.sentinel.grant(act, "hour")
    assert sim.sentinel.evaluate(act).verdict == "allow"
    clock.advance(minutes=59)
    assert sim.sentinel.evaluate(act).verdict == "allow"
    clock.advance(minutes=2)
    assert sim.sentinel.evaluate(act).verdict == "ask"


async def test_hour_grant_from_approval_card_uses_clock(sim, clock):
    act = Action("mail", "send", "write", target="dana@teammail.example", run_id="r1")
    approval = sim.sentinel.create_approval(act, sim.sentinel.evaluate(act), sim.main)
    sim.sentinel.decide(approval["id"], True, "hour")
    grant = sim.db.one("SELECT * FROM grants")
    assert grant["expires"] == clock.now() + 3600 and grant["created"] == clock.now()
    assert sim.db.get("approvals", approval["id"])["decided"] == clock.now()


def test_virtual_card_validity_follows_clock(clock):
    card = C.issue_virtual_card("Paper & Pine", 12.0, clock.now())
    clock.advance(minutes=11)
    with pytest.raises(ValueError, match="expired"):
        C.charge_virtual_card(card, "Paper & Pine", 12.0, clock.now())
    card = C.issue_virtual_card("Paper & Pine", 12.0, clock.now())
    with pytest.raises(ValueError, match="different merchant"):
        C.charge_virtual_card(card, "Evil Store", 12.0, clock.now())
    with pytest.raises(ValueError, match="different merchant or amount"):
        C.charge_virtual_card(card, "Paper & Pine", 99.0, clock.now())
    clock.advance(minutes=9)
    C.charge_virtual_card(card, "Paper & Pine", 12.0, clock.now())
    with pytest.raises(ValueError, match="already used"):
        C.charge_virtual_card(card, "Paper & Pine", 12.0, clock.now())


def test_order_timestamp_uses_clock(sim, clock):
    order = C.shop_buy(sim.db, "sku-201")
    assert sim.db.get("orders", order["order_id"])["created"] == clock.now()


def test_prompt_now_follows_clock(sim, clock):
    assert "Now: Wednesday 2030-01-02 08:30." in sim.agent.system_prompt()
    clock.advance(days=2, hours=1)
    assert "Now: Friday 2030-01-04 09:30." in sim.agent.system_prompt()


async def test_demo_brain_dates_follow_simulated_now(sim, clock):
    await sim.agent.send(sim.main, "Schedule dentist tomorrow at 3pm")
    approval = await sim.pending_approval()
    assert approval["params"]["start"] == "2030-01-03T15:00"
    sim.sentinel.decide(approval["id"], True)
    await sim.idle()
    assert sim.db.one("SELECT * FROM calendar WHERE title='Dentist'")["start"] == "2030-01-03T15:00"


def test_seed_and_calendar_window_follow_clock(sim, clock):
    events = C.calendar_list(sim.db, 7)
    assert events and all(e["start"].startswith("2030-01") for e in events)
    clock.advance(days=30)
    assert C.calendar_list(sim.db, 14) == []
    newest = sim.db.one("SELECT MAX(ts) AS t FROM mail")["t"]
    assert START - 86400 < newest < START


async def test_timestamps_use_clock(sim, clock):
    clock.advance(days=5)
    await sim.agent.send(sim.main, "hi")
    await sim.idle()
    assert {m["created"] for m in sim.msgs()} == {clock.now()}
    sim.db.log("note", "hello")
    assert sim.db.one("SELECT ts FROM activity ORDER BY id DESC")["ts"] == clock.now()
    mid = C.mail_receive(sim.db, "a@b.example", "s", "b")
    assert sim.db.get("mail", mid)["ts"] == clock.now()


def test_create_app_accepts_clock(cfg, clock):
    app = create_app(cfg, clock=clock)
    db = app.state.db
    assert db.clock is clock
    assert db.get("threads", db.main_thread_id)["created"] == clock.now()
    assert app.state.sentinel.db.clock is clock
