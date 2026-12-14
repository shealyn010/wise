"""Reflexion-style lessons (wisp/experience.py): relevant ones are shown beside a new request; when a request ends
with problems, the assistant reflects and writes one; a user's correction does the same. Off by default
(WISP_REFLECTION=1 turns it on): each reflection is an extra model call."""
from __future__ import annotations

from .. import experience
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
        return experience.use(self.agent.db, ctx, request) if self.on else None

    def end_request(self, ctx, kind, outcome, request):
        # ctx is a snapshot (Agent._end_run): the run may already be on its next request.
        self.agent._later(experience.on_run_end(self.agent, ctx, kind, outcome, request))

    def on_user_message(self, thread_id, msg):
        got = experience.correction(self.agent.db, thread_id, msg) if self.on else None
        if got:
            request, what, untrusted, tainted = got
            self.agent._later(experience.reflect(self.agent, request, what, f"msg:{msg['id']}", "user correction",
                                                 untrusted, tainted))
