"""Reflexion-style lessons (wisp/experience.py): relevant ones are shown beside a new request; when a request ends
with problems, the assistant reflects and writes one; a user's correction does the same. Off by default
(WISP_REFLECTION=1 turns it on): each reflection is an extra model call, and so is choosing the lessons for a request
once there are any (wisp/lesson_choice.py)."""
from __future__ import annotations

from .. import experience, failures, lesson_choice, lookback
from .base import Middleware


class Lessons(Middleware):
    name = "lessons"

    def setup(self, agent):
        super().setup(agent)
        agent.hooks.on("user_message", self.on_user_message, name="experience.correction")

    @property
    def on(self) -> bool:
        return bool(self.agent.cfg.reflection)

    async def on_request(self, ctx, request):
        if not self.on:
            return None
        tainted, untrusted = ctx.tainted, ctx.untrusted_seen
        db = self.agent.db
        rows = await lesson_choice.choose(self.agent, experience.subject(db, ctx, request), ctx) \
            if request != lookback.INSTRUCTION else []  # it brings its own lessons, for the chat it looks at
        note = experience.use(db, ctx, request, rows)
        # The answer will carry what the lesson says, so the conversation is labelled too, not only this run.
        if ctx.tainted and not tainted:
            self.agent._taint(ctx)
        if ctx.untrusted_seen and not untrusted:
            self.agent._mark_untrusted(ctx)
        return note

    def end_request(self, ctx, kind, outcome, request):
        # ctx is a snapshot (Agent._end_run): the run may already be on its next request. Scored now, so a correction
        # that comes next finds the record; only the reflection (a model call) runs later.
        if not self.on:
            return
        problems = experience.finish(self.agent.db, ctx, outcome)
        if problems:
            self.agent._later(experience.learn(self.agent, ctx, problems, request))

    def on_user_message(self, thread_id, msg):
        got = experience.correction(self.agent.db, thread_id, msg) if self.on else None
        if got:
            request, what, untrusted, tainted = got
            experience.corrected(self.agent.db, experience.answer_before(self.agent.db, thread_id, msg))
            self.agent._later(experience.reflect(self.agent, request, what, f"msg:{msg['id']}", "user correction",
                                                 untrusted, tainted, cause=failures.CORRECTION))
