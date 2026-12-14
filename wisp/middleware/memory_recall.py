"""Puts the memories relevant to a request in front of the model (wisp/memory/recall.py), once per request.

Chat requests and goal runs (which carried user.md before); scheduled tasks look memory up on demand. Showing a
memory puts the user's private data into the context, so the run is tainted, as PrivateMemory does for the
always-on profile; and the shown ids are recorded (memory_events "injected"), so what the model was told about the
user can always be traced.
"""
from __future__ import annotations

from ..memory import recall
from .base import Middleware


class MemoryRecall(Middleware):
    name = "memory_recall"

    async def on_request(self, ctx, request: str) -> str | None:
        if ctx.thread_id is None and ctx.goal_id is None:
            return None
        store = self.agent.memories
        rows = store.active()
        shown = {r["id"] for r in recall.profile(rows)}
        found = recall.relevant(rows, request or "", exclude=shown)
        if not found:
            return None
        if not ctx.tainted:
            self.agent._taint(ctx)
        if any(recall.outside(r) for r in found):  # outside content is entering the context
            self.agent._mark_untrusted(ctx)
        store.touch([r["id"] for r in found], ctx.run_id, query=(request or "")[:120])
        return recall.note(found)
