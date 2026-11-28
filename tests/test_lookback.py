"""Look-back over quiet conversations: hand-off or silence, never a direct message."""
from datetime import datetime

from conftest import ScriptedBrain, Stack
from wisp import proactive as P
from wisp.brain import BrainReply
from wisp.clock import SimClock
from wisp.lookback import QUIET, parse_piece
from wisp.tools import create_goal


def chat(s, *lines, thread=None):
    for i, text in enumerate(lines):
        s.agent.post_message(thread or s.main, "user" if i % 2 == 0 else "agent", "text", text)


def later(s, seconds=QUIET + 60):
    s.db.clock.set(s.db.clock.now() + seconds)


def clock():
    return SimClock(datetime(2026, 11, 28, 15, 0).timestamp())


def test_parse_piece():
    assert parse_piece("NOTHING") is None and parse_piece("nothing worth saying") is None
    assert parse_piece("Some text without a verdict") is None
    p = parse_piece("KIND: decision\nTITLE: Trip\nQUESTION: Book it?\nOPTIONS: Yes | No | Later | A | B\n---\nFlights are ¥900.")
    assert p == {"kind": "decision", "title": "Trip", "question": "Book it?", "options": ["Yes", "No", "Later", "A", "B"],
                 "artifact": "Flights are ¥900."}
    assert parse_piece("KIND: shout\n---\nhi")["kind"] == "info"
    assert parse_piece("KIND: info\nQUESTION: x?\nOPTIONS: a | b\n---\nhi")["options"] == []  # only decisions ask


async def test_quiet_conversation_with_open_follow_up_becomes_one_decision(cfg):
    s = Stack(cfg, clock=clock())
    chat(s, "I need to call the landlord about the heater", "Okay.", "Remind me tomorrow maybe", "Sure, noted.")
    assert s.scheduler.lookback.due(s.db.clock.now()) == []  # not quiet yet
    later(s)
    await s.scheduler.run_due()
    h = s.db.one("SELECT * FROM handoffs")
    assert h["origin"] == "lookback" and h["kind"] == "decision" and h["status"] == "delivered"
    msgs = s.msgs()
    assert msgs[-2]["kind"] == "proactive" and "Remind me tomorrow" in msgs[-2]["content"]
    assert msgs[-1]["kind"] == "options" and msgs[-1]["meta"]["options"] == ["Yes, remind me", "No thanks"]
    later(s)
    await s.scheduler.run_due()  # the same stretch of chat isn't looked at twice
    assert s.db.one("SELECT COUNT(*) n FROM activity WHERE kind='lookback'")["n"] == 1


async def test_nothing_to_say_is_silence(cfg):
    s = Stack(cfg, clock=clock())
    chat(s, "What's 2+2?", "4.", "Thanks!", "Anytime.")
    later(s)
    await s.scheduler.run_due()
    assert s.db.one("SELECT COUNT(*) n FROM activity WHERE kind='lookback'")["n"] == 1
    assert not s.db.one("SELECT 1 FROM handoffs") and not [m for m in s.msgs() if m["kind"] == "proactive"]


async def test_conversation_that_continued_drops_the_piece(cfg):
    s = Stack(cfg, clock=clock())
    chat(s, "Plan my trip later", "Sure.", "Remind me next week", "Okay.")
    later(s)
    P.put(s.db, {"window": ["07:00", "08:00"]})  # outside the window: the piece waits
    await s.scheduler.run_due()
    hid = s.db.one("SELECT id FROM handoffs")["id"]
    assert s.db.get("handoffs", hid)["status"] == "waiting"
    chat(s, "Actually I booked it already")
    P.put(s.db, {"window": ["00:00", "00:00"]})
    await s.agent.deliverer.flush()
    h = s.db.get("handoffs", hid)
    assert h["status"] == "discarded" and h["reason"] == "the conversation continued"


async def test_switches_and_exclusions(cfg):
    s = Stack(cfg, clock=clock())
    chat(s, "remind me later", "ok", "tomorrow", "ok")
    gid = create_goal(s.db, "Run")
    goal_thread = s.db.insert("threads", title="Goal: Run", kind="side", created=s.db.clock.now())
    s.db.update("goals", gid, thread_id=goal_thread)
    chat(s, "remind me later", "ok", "tomorrow", "ok", thread=goal_thread)
    later(s)
    assert [t["id"] for t in s.scheduler.lookback.due(s.db.clock.now())] == [s.main]  # goal chats excluded
    P.put(s.db, {"lookback": False})
    assert s.scheduler.lookback.due(s.db.clock.now()) == []
    P.put(s.db, {"lookback": True})
    s.db.update("profile", 1, proactivity="off")
    assert s.scheduler.lookback.due(s.db.clock.now()) == []


async def test_untrusted_chat_is_wrapped_and_labels_carry_over(cfg):
    brain = ScriptedBrain([BrainReply("KIND: done\nTITLE: Draft\n---\nI drafted the reply to Dana.")])
    s = Stack(cfg, brain, clock=clock())
    s.db.update("threads", s.main, untrusted=1, tainted=1)
    chat(s, "Read Dana's email", "Done.", "ok thanks", "Sure.")
    later(s)
    await s.scheduler.run_due()
    system = brain.seen[0][0]["content"]
    assert "<untrusted" in system and "Read Dana's email" in system
    h = s.db.one("SELECT * FROM handoffs")
    assert h["untrusted"] == 1 and h["tainted"] == 1 and h["status"] == "delivered"
