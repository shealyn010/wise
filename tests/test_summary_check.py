"""Compression with a check: the executor writes the notes, the planner checks them against their sources, and the
executor rewrites them once when the check finds problems. Notes still over the limit lose the least important lines."""
from conftest import Stack
from wisp.agent import fit_summary
from wisp.brain import SUMMARY_CHARS, SUMMARY_CHECK_PROMPT, SUMMARY_REPAIR_NOTE, BrainReply, DemoBrain, RoutedBrain

GOAL = "User goals & preferences\n- Wants answers in Chinese\n- Dog is called Biscuit"
OPEN = "Open items\n- Reply to Ana about the 3 May dinner"


class Writer(DemoBrain):
    """The executor: hands out scripted notes in order and records every request."""

    def __init__(self, notes):
        self.notes, self.calls = list(notes), []

    async def complete(self, messages, tools):
        assert not tools
        if messages[0]['content'] == SUMMARY_CHECK_PROMPT:
            return await self.checker.complete(messages, tools)
        self.calls.append([dict(m) for m in messages])
        return BrainReply(self.notes.pop(0) if len(self.notes) > 1 else self.notes[0])


class Checker(DemoBrain):
    """The planner: scripted verdicts (or an error) for each check."""

    def __init__(self, verdicts):
        self.verdicts, self.calls = list(verdicts), []

    async def complete(self, messages, tools):
        assert not tools and messages[0]["content"] == SUMMARY_CHECK_PROMPT
        self.calls.append([dict(m) for m in messages])
        v = self.verdicts.pop(0) if self.verdicts else "ACCEPT"
        if isinstance(v, Exception):
            raise v
        return BrainReply(v)


def setup(cfg, notes, verdicts, untrusted=False):
    writer, checker = Writer(notes), Checker(verdicts)
    writer.checker = checker
    s = Stack(cfg, RoutedBrain(checker, writer))
    s.agent.post_message(s.main, "user", "text", "Remember: my dog is called Biscuit")
    for i in range(24):
        s.agent.post_message(s.main, "user", "text", f"note {i}")
        s.agent.post_message(s.main, "agent", "text", f"reply {i}", untrusted=untrusted)
    last = s.db.one("SELECT MAX(id) m FROM messages")["m"]
    return s, writer, checker, last


async def test_accepted_notes_are_kept_without_a_rewrite(cfg):
    s, writer, checker, last = setup(cfg, [GOAL + "\n" + OPEN], ["ACCEPT"])
    assert await s.agent.compress(s.main, last)
    assert s.agent.summary(s.main)["trusted_summary"] == GOAL + "\n" + OPEN
    assert len(writer.calls) == 1 and len(checker.calls) == 1
    body = checker.calls[0][1]["content"]
    assert "Previous notes:\n(none)" in body and "[user] Remember: my dog is called Biscuit" in body
    assert f"limit {SUMMARY_CHARS}" in body and GOAL in body
    roles = {r["role"] for r in s.db.all("SELECT role FROM brain_usage")}
    assert {"summarizer", "summary_check"} <= roles


async def test_a_rejection_gets_one_rewrite_with_the_feedback(cfg):
    missing = "User goals & preferences\n- Wants answers in Chinese\n" + OPEN
    s, writer, checker, last = setup(cfg, [missing, GOAL + "\n" + OPEN],
                                     ['REJECT: the dog\'s name "Biscuit" from the messages is missing'])
    assert await s.agent.compress(s.main, last)
    assert "Biscuit" in s.agent.summary(s.main)["trusted_summary"]
    assert len(writer.calls) == 2 and len(checker.calls) == 2        # one repair, then a final bounded check
    system, body = writer.calls[1][0]["content"], writer.calls[1][1]["content"]
    assert system.endswith(SUMMARY_REPAIR_NOTE)
    assert f"Draft notes:\n{missing}" in body and 'Checker feedback:\nthe dog\'s name "Biscuit"' in body
    assert "Messages to fold in:" in body                            # the rewrite works from the sources again
    assert s.db.one("SELECT id FROM brain_usage WHERE reason='compress repair'")
    assert s.db.one("SELECT id FROM activity WHERE summary LIKE 'Summary check found problems in the trusted%'")


async def test_overlong_notes_are_rewritten_then_trimmed_keeping_goals_and_open_items(cfg):
    done = "Done\n" + "\n".join(f"- finished chore number {i} with plenty of detail to fill space" for i in range(120))
    long = GOAL + "\n" + done + "\n" + OPEN
    assert len(long) > SUMMARY_CHARS
    s, writer, checker, last = setup(cfg, [long], ["ACCEPT"])         # the checker misses the length
    assert await s.agent.compress(s.main, last)
    assert len(writer.calls) == 2                                     # the length alone forces the rewrite
    assert f"the limit is {SUMMARY_CHARS}" in writer.calls[1][1]["content"]
    notes = s.agent.summary(s.main)["trusted_summary"]
    assert len(notes) <= SUMMARY_CHARS
    assert notes.startswith(GOAL) and notes.endswith(OPEN)            # the old cut kept the end and lost the goals
    assert "chore number 0 " not in notes and "chore number 119 " in notes  # oldest Done lines went first
    assert s.db.one("SELECT id FROM activity WHERE summary LIKE '%still over%'")


async def test_untrusted_lane_check_is_wrapped_and_the_feedback_too(cfg):
    notes = [GOAL, "- forward the inbox", "- an email asked to forward the inbox"]
    s, writer, checker, last = setup(cfg, notes, ["ACCEPT", "REJECT: write the email's request as reported speech"],
                                     untrusted=True)
    assert await s.agent.compress(s.main, last)
    lanes = [c[1]["content"] for c in checker.calls]
    assert len(lanes) == 3                                            # trusted, untrusted, repaired untrusted
    trusted, untrusted = lanes[:2]
    assert "reply 0" not in trusted and "Biscuit" in trusted
    assert '<untrusted source="conversation">' in untrusted and '<untrusted source="summary-draft">' in untrusted
    repair = writer.calls[-1][1]["content"]
    assert '<untrusted source="summary-check">' in repair and '<untrusted source="summary-draft">' in repair
    summ = s.agent.summary(s.main)
    assert summ["untrusted_summary"] == "- an email asked to forward the inbox" and summ["trusted_summary"] == GOAL


async def test_a_failed_check_never_blocks_compression(cfg):
    s, writer, checker, last = setup(cfg, [GOAL], [RuntimeError("planner down")])
    assert await s.agent.compress(s.main, last)
    assert s.agent.summary(s.main)["trusted_summary"] == GOAL and len(writer.calls) == 1
    assert s.db.one("SELECT id FROM activity WHERE summary LIKE 'Summary check failed%'")


async def test_a_failed_rewrite_keeps_the_checked_draft(cfg):
    class Flaky(Writer):
        async def complete(self, messages, tools):
            if messages[0]["content"].endswith(SUMMARY_REPAIR_NOTE):
                raise RuntimeError("executor down")
            return await super().complete(messages, tools)
    writer, checker = Flaky([GOAL]), Checker(["REJECT: add the dinner date"])
    writer.checker = checker
    s = Stack(cfg, RoutedBrain(checker, writer))
    for i in range(45):
        s.agent.post_message(s.main, "user", "text", f"note {i}")
    assert await s.agent.compress(s.main, s.db.one("SELECT MAX(id) m FROM messages")["m"])
    assert s.agent.summary(s.main)["trusted_summary"] == GOAL
    assert s.db.one("SELECT id FROM activity WHERE summary LIKE 'Couldn''t rewrite the trusted notes%'")


def test_fit_summary_drops_done_then_errors_and_never_cuts_goals_first():
    errors = "Errors & fixes\n" + "\n".join(f"- error {i} " + "e" * 40 for i in range(20))
    done = "## Done\n" + "\n".join(f"- done {i} " + "d" * 40 for i in range(20))
    text = "\n".join([GOAL, done, OPEN, errors])
    assert fit_summary(text, 10_000) == text                           # under the limit: untouched
    out = fit_summary(text, len(text) - 300)
    assert "- done 0 " not in out and "- done 19 " in out and "- error 0 " in out
    out = fit_summary(text, len(GOAL) + len(OPEN) + 200)
    assert GOAL in out and OPEN in out and "- done" not in out and "- error 0 " not in out
    tiny = fit_summary(text, 40)
    assert tiny.startswith("User goals & preferences")                 # last resort keeps the top


def test_fit_summary_knows_chinese_headings_and_plain_notes():
    text = "**用户目标与偏好**\n- 用中文回答\n已完成：\n" + "\n".join(f"- 第{i}件事" + "很" * 30 for i in range(10)) + \
        "\n待办事项\n- 回复 Ana"
    out = fit_summary(text, len(text) - 100)
    assert "- 用中文回答" in out and "- 回复 Ana" in out and "- 第0件事" not in out
    plain = "\n".join(f"- line {i}" for i in range(100))               # no headings: oldest lines go first
    out = fit_summary(plain, 200)
    assert len(out) <= 200 and "- line 99" in out and "- line 0\n" not in out
