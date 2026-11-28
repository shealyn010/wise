"""Proactive hand-offs: checked against current facts before delivery; silence is a normal outcome."""
from conftest import ScriptedBrain, Stack
from wisp import connectors as C
from wisp import handoff as H
from wisp.brain import BrainReply
from wisp.tools import create_goal, create_task


def proactive(s):
    return [m for m in s.msgs() if m["kind"] == "proactive"]


def mail(s, subject="Quarterly budget review"):
    return C.mail_receive(s.db, "Dana <dana@example.com>", subject, "Can you send the numbers by Friday?", emit=False)


async def test_fresh_piece_is_delivered_with_its_one_decision(cfg):
    s = Stack(cfg)
    mid = mail(s)
    hid = H.submit(s.db, "lookback", None, "Dana's budget email", "Dana wants the numbers by Friday. Draft below.",
                   [f"mail:{mid}"], kind="decision", question="Send the draft?", options=["Send it", "Not yet", "x" * 99])
    assert await s.agent.deliverer.process(hid) == "delivered"
    msgs = s.msgs()
    assert msgs[-2]["kind"] == "proactive" and msgs[-2]["meta"]["handoff_id"] == hid
    assert msgs[-1]["kind"] == "options" and msgs[-1]["meta"]["options"] == ["Send it", "Not yet", "x" * 60]
    assert s.db.get("threads", s.main)["untrusted"] == 1  # carries outside content into Main


async def test_reason_gone_means_silence(cfg):
    s = Stack(cfg)
    mid = mail(s)
    hid = H.submit(s.db, "look", None, "Reply to Dana", "You haven't answered Dana yet.", [f"mail:{mid}"], kind="done")
    C.mail_send(s.db, "dana@example.com", "Re: Quarterly budget review", "Here you go")  # user replied meanwhile
    assert await s.agent.deliverer.process(hid) == "discarded"
    assert not proactive(s)
    assert s.db.get("handoffs", hid)["reason"] == "you already replied to that email"
    assert "Kept quiet" in s.db.one("SELECT summary FROM activity WHERE kind='handoff'")["summary"]


async def test_finished_goal_and_deleted_things_drop_the_piece(cfg):
    s = Stack(cfg)
    gid = create_goal(s.db, "Run a 10k")
    hid = H.submit(s.db, "goal", gid, "Run a 10k", "Next: book a race.", [f"goal:{gid}"], kind="done")
    s.db.update("goals", gid, status="done")
    assert await s.agent.deliverer.process(hid) == "discarded"
    tid = create_task(s.db, "Check prices", "check", 60)
    hid = H.submit(s.db, "task", tid, "Check prices", "Prices dropped.", [f"task:{tid}"], kind="awaited")
    s.db.execute("DELETE FROM tasks WHERE id=?", (tid,))
    assert await s.agent.deliverer.process(hid) == "discarded"
    assert not proactive(s)


async def test_changed_facts_rebuild_a_fresh_piece_without_tools(cfg):
    brain = ScriptedBrain([BrainReply("Your dentist moved to 4pm; leave at 3:30.")])
    s = Stack(cfg, brain)
    eid = C.calendar_create(s.db, "Dentist", s.db.clock.dt().replace(hour=23, minute=0).isoformat(timespec="minutes"))
    hid = H.submit(s.db, "look", None, "Dentist", "Dentist at 11pm; leave at 10:30.", [f"event:{eid}"], kind="done")
    s.db.update("calendar", eid, location="Main St")
    assert await s.agent.deliverer.process(hid) == "delivered"
    assert proactive(s)[-1]["content"] == "Your dentist moved to 4pm; leave at 3:30."
    sent = brain.seen[-1]
    assert sent[0]["content"].startswith("HANDOFF REBUILD") and "<untrusted" in sent[1]["content"]
    assert "Dentist at 11pm" not in proactive(s)[-1]["content"]  # not the old card with a correction


async def test_rebuild_can_decide_there_is_nothing_to_say(cfg):
    s = Stack(cfg, ScriptedBrain([BrainReply("SKIP")]))
    gid = create_goal(s.db, "Learn Spanish")
    hid = H.submit(s.db, "goal", gid, "Spanish", "Next: pick a course.", [f"goal:{gid}"], kind="done")
    s.db.update("goals", gid, next_action="already enrolled")
    assert await s.agent.deliverer.process(hid) == "discarded"


async def test_information_waits_and_rides_along(cfg):
    s = Stack(cfg)
    info = H.submit(s.db, "look", None, "Weather", "Sunny all weekend.", kind="info")
    assert await s.agent.deliverer.process(info) == "held"
    assert not proactive(s)
    done = H.submit(s.db, "task", None, "Inbox", "Filed 3 receipts into Finance.", kind="done")
    assert await s.agent.deliverer.process(done) == "delivered"
    text = proactive(s)[-1]["content"]
    assert text.startswith("Filed 3 receipts") and "**Also:**" in text and "Sunny all weekend." in text
    assert s.db.get("handoffs", info)["status"] == "delivered"


async def test_held_information_expires(cfg):
    s = Stack(cfg)
    info = H.submit(s.db, "look", None, "Weather", "Sunny.", kind="info")
    await s.agent.deliverer.process(info)
    s.db.update("handoffs", info, created=s.db.clock.now() - H.HELD_TTL - 1)
    await s.agent.deliverer.process(H.submit(s.db, "task", None, "Inbox", "Archived 2 newsletters.", kind="done"))
    assert s.db.get("handoffs", info)["status"] == "discarded" and "Sunny" not in proactive(s)[-1]["content"]


async def test_already_told_is_not_repeated_but_awaited_results_are(cfg):
    s = Stack(cfg)
    s.agent.post_message(s.main, "agent", "text", "Your package from Acme arrives tomorrow between 9 and 11.")
    dup = H.submit(s.db, "look", None, "Package", "Your package from Acme arrives tomorrow between 9 and 11!",
                   kind="done")
    assert await s.agent.deliverer.process(dup) == "discarded"
    assert s.db.get("handoffs", dup)["reason"] == "you were already told this"
    asked = H.submit(s.db, "task", None, "Package", "Your package from Acme arrives tomorrow between 9 and 11.",
                     kind="awaited")
    assert await s.agent.deliverer.process(asked) == "delivered"


async def test_came_up_in_chat_since(cfg):
    s = Stack(cfg)
    mid = mail(s)
    hid = H.submit(s.db, "look", None, "Dana", "Dana is waiting on numbers.", [f"mail:{mid}"], kind="done")
    s.agent.post_message(s.main, "user", "text", f"帮我看看这封邮件（#{mid}）")
    assert await s.agent.deliverer.process(hid) == "discarded"
    assert s.db.get("handoffs", hid)["reason"] == "it already came up in a chat"


async def test_scheduled_task_result_goes_through_the_handoff(cfg):
    s = Stack(cfg)
    tid = create_task(s.db, "Remind me", "Remind the user: stretch", 60)
    run = await s.scheduler.run_task(tid)
    h = s.db.one("SELECT * FROM handoffs")
    assert h["origin"] == "task" and h["kind"] == "urgent" and h["status"] == "delivered"  # a reminder
    assert run["surfaced"] == 1 and proactive(s)[-1]["meta"]["task_id"] == tid
    assert s.db.get("threads", s.main)["tainted"] == 1 and s.db.get("threads", s.main)["untrusted"] == 1


async def test_same_email_told_by_another_update_is_not_repeated(cfg):
    s = Stack(cfg)
    mid = mail(s, "Your parcel arrives tomorrow")
    s.agent.post_message(s.main, "agent", "proactive", "What's new: • Your parcel arrives tomorrow (Courier)")
    info = H.submit(s.db, "look", None, "New mail", "1 new email: Courier — parcel", [f"mail:{mid}"], kind="info")
    assert await s.agent.deliverer.process(info) == "discarded"
    assert s.db.get("handoffs", info)["reason"] == "you were already told this"
