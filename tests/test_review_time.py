"""The result reviewer is told the same date and time as the model whose answer it checks. Found in the DeepSeek
calibration of 2026-12-25: the executor saw "Now: ...", the reviewer did not, so it sent back a correct "已过期 3 天"
as unsupported, and Wise learned "没有提供当前日期就不要推算" from it."""
import dataclasses
import re
from datetime import date, datetime, timedelta

import pytest

from conftest import Stack, calls
from wisp.brain import BrainReply
from wisp.clock import SimClock, resolve_tz
from wisp.result_review import REPAIR_PROMPT, REVIEW_PROMPT
from wisp.tools import RunContext, create_goal

NOW = re.compile(r"Now: \w+ (\d{4}-\d\d-\d\d) (\d\d:\d\d)\. Time zone: [^\n]+")


def told(text: str) -> date:
    return date.fromisoformat(NOW.search(text).group(1))


class Dated:
    """An executor that works out a date from the time it is given, and a reviewer that can only check the claim
    against the time in ITS prompt. Like the real one, it rejects what it can't derive."""
    name = "dated"

    def __init__(self, say, holds, before_answer=lambda: None):
        self.say, self.holds, self.before_answer = say, holds, before_answer
        self.executor, self.reviews, self.repairs, self.steps = [], [], [], 0

    async def complete(self, messages, tools):
        first, text = messages[0]["content"], "\n".join(str(m.get("content") or "") for m in messages)
        if first.startswith(REVIEW_PROMPT):
            self.reviews.append(text)
            if not NOW.search(text):
                return BrainReply("REJECT: the evidence doesn't give the current date")
            claim = text.split("Candidate:")[1]
            return BrainReply("ACCEPT" if self.holds(told(text), claim) else "REJECT: the date is wrong")
        if first.startswith(REPAIR_PROMPT):
            self.repairs.append(text)
            return BrainReply("repaired")
        self.executor.append(text)
        self.steps += 1
        if self.steps == 1:
            return calls(("goal_list", {}))
        self.before_answer()
        return BrainReply(self.say(told(text)))


def sim(cfg, when: datetime, brain, zone="Asia/Shanghai") -> Stack:
    ts = when.replace(tzinfo=resolve_tz(zone)).timestamp()
    s = Stack(cfg, brain=brain, clock=SimClock(ts))
    s.db.update("profile", 1, timezone=zone)
    s.db.apply_timezone()
    return s


async def ask(s, text="看一下待办的日期"):
    await s.agent.send(s.main, text)
    await s.idle()


DUE = date(2030, 2, 27)
CASES = {  # name: (time of the request, what the answer says, whether it holds on a given day)
    "overdue": (datetime(2030, 3, 2, 10), lambda d: f"已过期 {(d - DUE).days} 天",
                lambda d, c: f"已过期 {(d - DUE).days} 天" in c),  # across the end of February
    "today": (datetime(2030, 2, 27, 0, 5), lambda d: "今天到期" if d == DUE else "没有",
              lambda d, c: ("今天到期" in c) == (d == DUE)),
    "tomorrow": (datetime(2030, 2, 26, 23, 55), lambda d: "明天到期" if d + timedelta(days=1) == DUE else "没有",
                 lambda d, c: ("明天到期" in c) == (d + timedelta(days=1) == DUE)),
    "tomorrow is next month": (datetime(2030, 1, 31, 12), lambda d: f"明天是 {d + timedelta(days=1)}",
                               lambda d, c: f"明天是 {d + timedelta(days=1)}" in c),
    "tomorrow is next year": (datetime(2030, 12, 31, 22), lambda d: f"明天是 {d + timedelta(days=1)}",
                              lambda d, c: f"明天是 {d + timedelta(days=1)}" in c),
}


@pytest.mark.parametrize("case", CASES)
async def test_a_right_date_passes_review(cfg, case):
    when, say, holds = CASES[case]
    brain = Dated(say, holds)
    s = sim(cfg, when, brain)
    await ask(s)
    assert len(brain.reviews) == 1, "a right answer was sent back"
    assert s.agent_texts()[-1] == say(when.date())


async def test_a_wrong_date_is_still_sent_back(cfg):
    brain = Dated(lambda d: "已过期 9 天", CASES["overdue"][2])
    s = sim(cfg, CASES["overdue"][0], brain)
    await ask(s)
    assert "the date is wrong" in brain.executor[-1]


async def test_the_reviewer_gets_the_very_line_the_executor_got(cfg):
    """The simulated time and the user's zone, not the machine's."""
    brain = Dated(lambda d: "好", lambda d, c: True)
    s = sim(cfg, datetime(2031, 5, 6, 7, 8), brain, "Asia/Tokyo")
    await ask(s)
    line = NOW.search(brain.executor[0]).group(0)
    assert line.startswith("Now: Tuesday 2031-05-06 07:08. Time zone: Asia/Tokyo")
    assert NOW.search(brain.reviews[0]).group(0) == line
    assert NOW.search(brain.reviews[0].split("Evidence:")[0]), "the time is ours, not part of the evidence"


async def test_midnight_passing_during_the_run_does_not_change_the_day_reviewed(cfg):
    brain = Dated(CASES["tomorrow"][1], CASES["tomorrow"][2])
    s = sim(cfg, CASES["tomorrow"][0], brain)
    brain.before_answer = lambda: s.db.clock.advance(minutes=10)
    await ask(s)
    assert s.db.clock.dt().date() == DUE and told(brain.reviews[0]) == DUE - timedelta(days=1)
    assert len(brain.reviews) == 1


async def test_the_next_request_is_reviewed_with_its_own_time(cfg):
    brain = Dated(lambda d: f"今天是 {d}", lambda d, c: f"今天是 {d}" in c)
    s = sim(cfg, datetime(2030, 1, 31, 12), brain)
    await ask(s)
    s.db.clock.advance(days=1)
    brain.steps = 0
    await ask(s)
    assert [told(r) for r in brain.reviews] == [date(2030, 1, 31), date(2030, 2, 1)]


async def test_the_last_resort_repair_knows_the_time_too(cfg):
    brain = Dated(lambda d: "已过期 9 天", CASES["overdue"][2])
    s = sim(dataclasses.replace(cfg, max_steps=2), CASES["overdue"][0], brain)
    await ask(s)
    assert [told(r) for r in brain.repairs] == [date(2030, 3, 2)]


async def test_a_workflow_is_reviewed_with_the_time_its_last_step_was_given(cfg):
    """Its steps may have run on another day than the review."""
    brain = Dated(lambda d: f"今天是 {d}", lambda d, c: f"今天是 {d}" in c)
    s = sim(cfg, datetime(2030, 1, 31, 23, 58), brain)
    brain.before_answer = lambda: s.db.clock.advance(minutes=5)
    wid = s.agent.workflows.create("dates", [{"id": "a", "task": "哪天"}])
    assert (await s.agent.workflows.wait(wid, 10))["status"] == "done"
    await s.agent.workflows.close()
    assert [told(r) for r in brain.reviews] == [date(2030, 1, 31)] and not brain.repairs


async def test_the_goal_acceptance_check_is_told_the_time(cfg):
    seen = []

    class Accept:
        name = "a"

        async def complete(self, messages, tools):
            seen.append(messages[-1]["content"])
            return BrainReply("ACCEPT")
    s = sim(cfg, datetime(2030, 3, 2, 10), Accept())
    gid = create_goal(s.db, "周五前交报告")
    ctx = RunContext(s.db, s.bus, s.sentinel, cfg.workspace, "r", None, goal_id=gid)
    await s.agent._accept(ctx)
    assert told(seen[0]) == date(2030, 3, 2)


async def test_every_step_of_a_workflow_is_reviewed_with_its_own_time(cfg):
    """Also when the user changes the time zone, or a step waited past midnight for a shared resource."""
    brain = Dated(lambda d: f"今天是 {d}", lambda d, c: True)
    s = sim(cfg, datetime(2030, 1, 31, 23, 58), brain)

    def later():
        s.db.clock.advance(minutes=5)
        brain.steps = 0
    brain.before_answer = later
    flows = s.agent.workflows
    lock = flows._lock("file:a.txt")
    await lock.acquire()
    wid = flows.create("dates", [{"id": "a", "task": "哪天", "resources": ["file:a.txt"]},
                                 {"id": "b", "task": "第二天呢", "depends_on": ["a"]}])
    await s.wait_for(lambda: flows.node(wid, "a")["status"] == "running")
    s.db.clock.advance(minutes=4)  # it started waiting on the 31st and was asked on the 1st
    lock.release()
    assert (await flows.wait(wid, 10))["status"] == "done"
    asked = [NOW.search(t).group(0) for t in brain.executor]
    assert "2030-02-01 00:02" in asked[0]
    assert set(NOW.findall(brain.reviews[0].split("Evidence:")[0])) == {NOW.search(a).groups() for a in asked}
    await flows.close()
