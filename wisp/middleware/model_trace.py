"""Every model call is recorded: a span on the Runs page (wisp/trace.py) and a brain_usage row for the token counts.
Outermost, so retries inside count as one call and its time includes them."""
from __future__ import annotations

import time

from .. import trace
from .base import Middleware, ModelCall


def label(brain) -> str:
    return getattr(brain, "label", None) or getattr(brain, "name", "brain")


class ModelTrace(Middleware):
    name = "model_trace"

    async def wrap_model(self, call: ModelCall, call_next):
        ctx, db = call.ctx, self.agent.db
        if ctx is None:
            return await call_next(call)
        started, t0 = db.clock.now(), time.perf_counter()
        try:
            reply = await call_next(call)
        except Exception as e:
            trace.record(db, ctx, "model", call.role, started, (time.perf_counter() - t0) * 1000, status="error",
                         output=str(e), reason=call.reason, escalated=call.escalated, brain=label(call.brain))
            raise
        usage = reply.usage or {}
        names = ", ".join(c.name for c in reply.tool_calls)
        cached = int(getattr(reply, "cached_tokens", 0) or 0)
        trace.record(db, ctx, "model", call.role, started, (time.perf_counter() - t0) * 1000,
                     input=(call.messages[-1].get("content") or "")[-300:] if call.messages else "",
                     output=f"→ {names}" if names else (reply.content or ""), usage=usage, cached=cached,
                     reason=call.reason, escalated=call.escalated, brain=label(call.brain), tools=len(call.tools),
                     # what the model wrote alongside its tool calls: its visible line of thought between steps
                     said=(reply.content or "")[:trace.PREVIEW] if names else "")
        ctx.tokens += sum(usage.values())
        db.insert("brain_usage", ts=db.clock.now(), run_id=ctx.run_id, thread_id=ctx.thread_id, task_id=ctx.task_id,
                  goal_id=ctx.goal_id, step=ctx.steps, role=call.role, brain=label(call.brain),
                  prompt_tokens=int(usage.get("prompt_tokens", 0)),
                  completion_tokens=int(usage.get("completion_tokens", 0)), escalated=int(call.escalated),
                  reason=call.reason, cached_tokens=cached)
        return reply
