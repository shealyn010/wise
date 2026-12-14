"""Chat runs carry the user's always-on memory (user.md) in their prompt: that is private data, so the run is tainted
before its first step and later egress needs approval. Background runs load memory on demand (memory_read taints)."""
from __future__ import annotations

from .base import Middleware


class PrivateMemory(Middleware):
    name = "private_memory"
    critical = True

    def before_step(self, ctx, messages):
        if ctx.thread_id is not None and not ctx.tainted and self.agent.memory_text():
            self.agent._taint(ctx)
