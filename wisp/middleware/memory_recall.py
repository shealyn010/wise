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
        found = recall.relevant(rows, request or "", exclude=shown, context=self._context(ctx, request or ""))
        if not found:
            return None
        if not ctx.tainted:
            self.agent._taint(ctx)
        if any(recall.outside(r) for r in found):  # outside content is entering the context
            self.agent._mark_untrusted(ctx)
        store.touch([r["id"] for r in found], ctx.run_id, query=(request or "")[:120])
        return recall.note(found)

    def _context(self, ctx, request: str) -> str:
        """The user's previous messages in this conversation (recall's context channel): a follow-up like
        "那她呢" has little to match on its own. Only the user's own messages."""
        if ctx.thread_id is None:
            return ""
        rows = self.agent.db.all("SELECT content FROM messages WHERE thread_id=? AND role='user' AND kind='text' "
                                 "ORDER BY id DESC LIMIT 4", (ctx.thread_id,))
        earlier = [r["content"] for r in rows if r["content"] and r["content"] not in request][:2]
        return "\n".join(c[:300] for c in earlier)
