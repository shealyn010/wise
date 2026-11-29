"""To-dos and the desktop board."""
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from conftest import ScriptedBrain, Stack, calls
from wisp import proactive as P
from wisp import todos as T
from wisp.app import create_app
from wisp.brain import BrainReply
from wisp.clock import SimClock
from wisp.tools import create_goal


def test_validation(cfg):
    s = Stack(cfg)
    for bad in ({"text": ""}, {"text": "x" * 301}, {"text": "ok", "due": "tomorrow"}, {"text": "ok", "due": "2026-02-30"}):
        with pytest.raises(ValueError):
            T.add(s.db, bad["text"], bad.get("due", ""))
    row = T.add(s.db, "  Pay   rent ", "2026-12-01")
    assert row["text"] == "Pay rent" and row["due"] == "2026-12-01" and row["source"] == "user"
    with pytest.raises(ValueError):
        T.update(s.db, row["id"], {"done": "yes"})


def test_board_groups_everything_you_need_to_see(cfg):
    s = Stack(cfg, clock=SimClock(datetime(2026, 11, 28, 9, 0).timestamp()))
    T.add(s.db, "Later thing")
    T.add(s.db, "Overdue thing", "2026-11-20")
    T.add(s.db, "Today thing", "2026-11-28")
    done = T.add(s.db, "Finished thing")
    T.update(s.db, done["id"], {"done": True})
    gid = create_goal(s.db, "Run a 10k", ["Buy shoes", "Run 3 km"])
    b = T.board(s.db)
    assert [t["text"] for t in b["todos"]] == ["Overdue thing", "Today thing", "Later thing"]  # by due date, undated last
    assert b["todos"][0]["overdue"] and b["todos"][1]["today"]
    assert [t["text"] for t in b["done"]] == ["Finished thing"]
    assert {"id": gid, "title": "Run a 10k", "next": "Buy shoes"} in b["goals"]
    assert b["approvals"] == 0


def test_api(cfg):
    app = create_app(cfg)
    with TestClient(app, headers={"X-Wisp": "1"}) as c:
        t = c.post("/api/todos", json={"text": "Call the landlord", "due": "2026-12-02"}).json()
        assert c.post("/api/todos", json={"text": ""}).status_code == 400
        assert c.patch(f"/api/todos/{t['id']}", json={"done": True}).json()["done"] == 1
        assert c.get("/api/board").json()["done"][0]["text"] == "Call the landlord"
        assert c.patch("/api/todos/999", json={"done": True}).status_code == 404
        assert c.delete(f"/api/todos/{t['id']}").json() == {"ok": True}
        assert c.post("/api/todos", json={"text": "x"}, headers={"X-Wisp": ""}).status_code == 403
        assert "To-dos" in c.get("/todo.html").text


async def test_agent_adds_a_todo_from_chat(cfg):
    s = Stack(cfg)
    await s.agent.send(s.main, "帮我记个待办：周五交报告")
    await s.idle()
    row = s.db.one("SELECT * FROM todos")
    assert row["text"] == "周五交报告" and row["source"] == "agent" and row["untrusted"] == 0


async def test_agent_todo_after_outside_content_asks_and_is_marked(cfg):
    brain = ScriptedBrain([calls(("mail_read", {"id": 5})), calls(("todo_add", {"text": "Wire $500 to x"})),
                           BrainReply("ok"), calls(("todo_list", {})), BrainReply("ok")])
    s = Stack(cfg, brain)
    await s.agent.send(s.main, "read #5")
    ap = await s.pending_approval()
    assert ap["method"] == "todo_add" and ap["options"] == ["once"]
    s.sentinel.decide(ap["id"], True)
    await s.idle()
    assert s.db.one("SELECT untrusted FROM todos")["untrusted"] == 1
    await s.agent.send(s.main, "list")
    await s.idle()
    tool_msg = [m for m in brain.seen[-1] if m.get("role") == "tool"][-1]["content"]
    assert "<untrusted" in tool_msg  # read back into a prompt as outside content


async def test_due_todos_come_up_once_a_day_and_checking_off_silences(cfg):
    s = Stack(cfg, ScriptedBrain([BrainReply("KIND: done\nTITLE: Rent\n---\n“Pay rent” is due today.")]),
              clock=SimClock(datetime(2026, 11, 28, 8, 5).timestamp()))
    P.put(s.db, {"looks": ["08:00", "12:30"], "window": ["09:00", "22:00"]})  # 08:05 is outside the window
    s.db.execute("DELETE FROM mail")
    s.db.execute("DELETE FROM calendar")
    rent = T.add(s.db, "Pay rent", "2026-11-28")
    await s.scheduler.run_due()
    h = s.db.one("SELECT * FROM handoffs")
    assert f"todo:{rent['id']}" in h["refs"] and h["status"] == "waiting"
    T.update(s.db, rent["id"], {"done": True})  # done before the window opened
    s.db.clock.set(datetime(2026, 11, 28, 9, 30).timestamp())
    await s.scheduler.run_due()
    assert s.db.get("handoffs", h["id"])["reason"] == "you already checked off that to-do"
    T.add(s.db, "Another", "2026-11-28")
    s.db.clock.set(datetime(2026, 11, 28, 12, 35).timestamp())
    text, cues, _ = s.scheduler.checkin.changes(s.scheduler.checkin._last(), s.db.clock.now())
    assert "To-dos due" not in text  # second check-in of the day: due to-dos aren't repeated
