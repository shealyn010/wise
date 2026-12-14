"""A reply cut off at the output limit (finish_reason "length") never runs half-written tool calls (after deer-flow's
model_length_finish_reason_middleware).

Text that was cut stays as it is. Tool calls in a cut reply are dropped: their arguments may be incomplete JSON, or
complete JSON missing its last fields. The call is made once more with a note asking for fewer, smaller calls; if
that is cut too, the step ends with a short message for the user instead of running anything."""
from __future__ import annotations

from dataclasses import replace

from ..lang import say
from .base import Middleware, ModelCall

CUT = {"length", "max_tokens", "max_output_tokens"}
RETRY_NOTE = ("Your previous reply hit the output limit, so its tool calls were cut off and none of them ran. "
              "Make fewer tool calls in this step and keep each one's arguments short (write long text to a file "
              "in several smaller steps).")


def was_cut(reply) -> bool:
    return (getattr(reply, "finish_reason", "") or "").lower() in CUT


class OutputLimit(Middleware):
    name = "output_limit"

    async def wrap_model(self, call: ModelCall, call_next):
        reply = await call_next(call)
        if not was_cut(reply) or not reply.tool_calls:
            if was_cut(reply):
                self.agent.db.log("truncated", "A model reply hit the output limit (text kept as it is)",
                                  getattr(call.ctx, "run_id", None))
            return reply
        db, run_id = self.agent.db, getattr(call.ctx, "run_id", None)
        dropped = ", ".join(c.name for c in reply.tool_calls)
        db.log("truncated", f"A model reply hit the output limit; its tool calls were not run ({dropped})", run_id)
        again = await call_next(replace(call, messages=call.messages + [{"role": "system", "content": RETRY_NOTE}]))
        # The dropped reply was paid for (usually the biggest: it ran to the cap): budgets count it.
        usage = dict(again.usage or {})
        for k, v in (reply.usage or {}).items():
            usage[k] = int(usage.get(k, 0)) + int(v)
        again.usage = usage
        again.cached_tokens = int(again.cached_tokens or 0) + int(reply.cached_tokens or 0)
        if not was_cut(again) or not again.tool_calls:
            return again
        db.log("truncated", "The retry hit the output limit too; nothing was run", run_id)
        if call.ctx is not None and call.ctx.thread_id is None:
            # A background run or workflow step must not end "done" with a note as its result.
            raise RuntimeError("the model's replies kept hitting the output limit; nothing was run")
        again.tool_calls = []
        again.content = say(db, "My reply hit the output limit before I could act on it, so nothing was run. "
                                "Say “continue” and I'll do it in smaller pieces.",
                            "这一步的回复超出了输出长度上限，还没执行就被截断了，所以什么都没做。回复“继续”，我会分成小步接着做。")
        return again
