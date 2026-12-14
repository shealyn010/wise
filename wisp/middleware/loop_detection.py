"""Stop a run that keeps making the same call and getting the same answer (after deer-flow's
loop_detection_middleware).

A repeat is the same tool with the same arguments returning the same result as last time: polling something that
changes (a workflow, a job page) isn't a loop. At WARN repeats the next step gets a note to stop and wrap up; at
HARD the model's next tool calls are dropped and it is asked once more, without tools, to answer from what it has.
Counts start over with each request (RunContext.new_request).

With two model tiers the router also sends any exact repeat of an earlier call to the planner (Agent._unusable);
this works for a single model too, and only stops calls that really go nowhere."""
from __future__ import annotations

import hashlib
import json

from .base import Middleware

WARN, HARD = 3, 5
WARNING = ("[LOOP DETECTED] You have made the same tool call several times and got the same result each time. "
           "Calling it again won't change anything: stop repeating it. Answer with what you have, or try a "
           "different approach if one is really needed.")
FORCED = ("[FORCED STOP] The same tool calls kept returning the same results, so no more tools will run in this "
          "request. Write your final answer now from what you already found; say plainly what you couldn't finish.")


def signature(name: str, args) -> str:
    return name + json.dumps(args, sort_keys=True, ensure_ascii=False, default=str)


class LoopDetection(Middleware):
    name = "loop_detection"

    def after_tool(self, ctx, tool, name, args, result):
        sig = signature(name, args)
        digest = hashlib.sha256(result.encode("utf-8", "replace")).hexdigest()[:16]
        last = ctx.loop.get(sig)
        count = last[1] + 1 if last and last[0] == digest else 1
        ctx.loop[sig] = (digest, count)
        if count == WARN:
            ctx.loop_note = WARNING
            self.agent.db.log("loop", f"{name} returned the same result {count} times in a row; warned", ctx.run_id)
        if count >= HARD and not ctx.loop_stop:
            ctx.loop_stop = True
            self.agent.db.log("loop", f"{name} returned the same result {count} times in a row; stopping tool use",
                              ctx.run_id)
        return result

    def tail_notes(self, ctx):
        note, ctx.loop_note = ctx.loop_note, ""
        return [note] if note else []

    async def after_step(self, ctx, messages, reply):
        if not ctx.loop_stop or not reply.tool_calls:
            return reply
        # Tools stay in the request (the history has tool calls; some endpoints reject that without a tools list);
        # whatever the model calls anyway is dropped.
        final = await self.agent._think(messages + [{"role": "system", "content": FORCED}], ctx=ctx,
                                        role="planner" if self.agent.routed else "single", reason="loop stopped")
        final.tool_calls = []
        if not (final.content or "").strip():
            from ..lang import say
            final.content = say(self.agent.db, "I stopped: the same steps kept giving the same result. "
                                               "Tell me how you'd like to continue.",
                                "我先停下了：同样的操作反复得到同样的结果。告诉我接下来想怎么做。")
        return final
