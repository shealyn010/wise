"""Plan-and-Execute for long requests (wisp/planning.py has the plan itself).

A request that looks long gets a plan before its first step; one that is still going after PLAN_AFTER steps gets
one then. The plan rides along after the messages of every step (the end of the prompt: the cached prefix stays the
same). After each step's tools, a plan that failed a step or stalled for STALL steps is revised, at most
MAX_REPLANS times. Up-front plans are for chat; a background run gets one after PLAN_AFTER steps, a workflow step
(already one piece of a plan) never. Off with WISP_PLAN_EXECUTE=0."""
from __future__ import annotations

from .. import failures, planning
from .base import Middleware


def recent_results(messages: list[dict], n: int = 4) -> str:
    """The last few tool results, for a plan revision (outside text stays data: the planner has no tools)."""
    tools = [m for m in messages if m.get("role") == "tool"][-n:]
    return "\n".join(f"[{m.get('name')}] {str(m.get('content'))[:600]}" for m in tools)


class PlanAndExecute(Middleware):
    name = "plan_execute"

    @property
    def on(self) -> bool:
        return bool(self.agent.cfg.plan_execute)

    async def on_request(self, ctx, request):
        if (self.on and not ctx.plan_tried and ctx.thread_id is not None and planning.looks_long(request)):
            self.agent.set_status("Planning")
            ctx.plan_tried = True
            ctx.plan = await planning.make(self.agent, ctx, request)

    def tail_notes(self, ctx):
        return [planning.note(ctx.plan)] if ctx.plan else []

    async def after_tools(self, ctx, messages):
        if not self.on or ctx.workflow is not None:
            return
        if ctx.plan is None:
            if ctx.steps >= planning.PLAN_AFTER and not ctx.plan_tried:
                ctx.plan_tried = True  # one try per request: an unusable answer isn't retried on every step
                ctx.plan = await planning.make(self.agent, ctx, ctx.request)
            return
        if planning.wants_replan(ctx.plan, ctx.steps):
            failed = [s for s in ctx.plan.steps if s["status"] == "failed"]
            ctx.problems.extend(failures.from_text(f"plan step failed: {s['title']}"
                                                   + (f" ({s['note']})" if s["note"] else ""), failures.PLANNING,
                                                   reason=s["note"])  # "整理网络安全岗位" is a title, not an outage
                                for s in failed)
            if not failed:
                ctx.problems.append(failures.Problem(f"no progress on the plan for {planning.STALL} steps",
                                                     failures.PLANNING))
            revised = await planning.make(self.agent, ctx, ctx.request, recent_results(messages))
            if revised is not None:
                ctx.plan = revised
            else:
                ctx.plan.replans = planning.MAX_REPLANS  # the planner gave nothing usable: stop asking
