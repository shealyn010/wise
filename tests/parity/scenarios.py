"""Background-run scenarios for the loop parity check (tests/parity/test_parity.py).

Each one drives Agent.background() (directly, or through the goal runner) with scripted brains and real tools, and
covers one behaviour of the legacy loop that a new loop must keep: routing and redo, step caps, the output limit,
compaction, deferred tools, approvals, workflow guards, cancellation. All are deterministic: a fixed simulated
clock in UTC, scripted replies, no network, no wall-clock waits except the one asyncio.timeout case."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable

import httpx

from conftest import ScriptedBrain, Stack, calls
from wisp.brain import BrainReply, DemoBrain, RoutedBrain, ToolCall
from wisp.clock import SimClock
from wisp.config import Config
from wisp.tools import create_goal

from .recorder import TraceRecorder

START = 1_900_000_000.0  # 2030-03-17, a fixed "now" for every scenario
USAGE = {"prompt_tokens": 100, "completion_tokens": 10}
HANG = object()  # a scripted reply that never comes (the brain waits until cancelled)


class Script(ScriptedBrain):
    """ScriptedBrain with a name (for routed tiers), default usage, and HANG."""

    def __init__(self, replies, name="scripted"):
        super().__init__(replies)
        self.name = self.label = name

    async def complete(self, messages, tools):
        if self.replies and self.replies[0] is HANG:
            self.replies.pop(0)
            await asyncio.Event().wait()
        r = await super().complete(messages, tools)
        r.usage = r.usage or dict(USAGE)
        return r


def status_error(code: int, body: str = "", headers=None):
    """A scripted reply that fails as the provider would (the brain raises it; called with the messages)."""
    def fail(messages):
        req = httpx.Request("POST", "http://model/v1/chat/completions")
        raise httpx.HTTPStatusError("boom", request=req, response=httpx.Response(code, text=body, headers=headers or {},
                                                                                  request=req))
    return fail


def cut(name="todo_add", args=None):
    """A reply cut at the output limit (a fresh object each time: OutputLimit edits the reply)."""
    return lambda m: BrainReply(tool_calls=[ToolCall(name, args or {"text": "half"})], finish_reason="length",
                                usage={"prompt_tokens": 100, "completion_tokens": 4000})


class Env:
    """One scenario's world: a Stack in tmp_path with a recorder installed."""

    def __init__(self, tmp_path: Path):
        self.tmp = Path(tmp_path)
        self.stack: Stack | None = None
        self.recorder: TraceRecorder | None = None

    def make(self, brain, **cfg) -> Stack:
        base = dict(data_dir=self.tmp, scheduler_enabled=False, allow_private_egress=False, plan_execute=False,
                    reflection=False, defer_tools=False)
        s = Stack(Config(**{**base, **cfg}), brain, clock=SimClock(START))
        s.db.execute("UPDATE profile SET timezone='UTC' WHERE id=1")  # the prompt's clock line, on any machine
        s.db.apply_timezone()
        self.stack, self.recorder = s, TraceRecorder(s, self.tmp)
        return s

    async def bg(self, instruction: str, **kw):
        """agent.background; an exception is part of the trace (the recorder keeps it), not a scenario failure."""
        try:
            return await self.stack.agent.background(instruction, **kw)
        except Exception:
            return None

    async def close(self) -> None:
        if self.stack is not None:
            # Agent.wait_hooks, plus a yield per round: it spins without yielding when every task left in the set
            # has finished but its done-callback (which removes it) hasn't run yet.
            hooks = self.stack.agent._hook_tasks
            while hooks:
                await asyncio.gather(*list(hooks), return_exceptions=True)
                await asyncio.sleep(0)
            await self.stack.agent.workflows.close()


def in_workflow(stop_check=None):
    """on_ctx for a run that is one step of a workflow (no engine: the fields are what the loop looks at)."""
    def setup(ctx):
        ctx.workflow, ctx.source, ctx.stop_check = (1, "a"), "workflow #1 step a", stop_check
    return setup


@dataclass
class Scenario:
    name: str
    run: Callable[[Env], Awaitable[None]]
    doc: str = ""


SCENARIOS: dict[str, Scenario] = {}


def scenario(fn):
    name = fn.__name__.removeprefix("s_")
    SCENARIOS[name] = Scenario(name, fn, (fn.__doc__ or "").strip())
    return fn


def tiers(planner_replies, executor_replies):
    return RoutedBrain(Script(planner_replies, "planner"), Script(executor_replies, "executor"))


# -- basics ---------------------------------------------------------------------------------------------------
@scenario
async def s_plain_answer(env):
    """No tools: one step, the reply is the result."""
    env.make(Script([BrainReply("All quiet today.")]))
    await env.bg("check things")


@scenario
async def s_reasoning_and_text_with_tools(env):
    """A tool step with visible text and reasoning: the assistant turn replays both."""
    env.make(Script([BrainReply("Let me look.", reasoning="I should list the to-dos first.",
                                tool_calls=[ToolCall("todo_list", {})]), BrainReply("Nothing to do.")]))
    await env.bg("what's left to do?")


@scenario
async def s_unknown_tool(env):
    """Single brain: an unknown tool is an ERROR result and asks for escalation."""
    env.make(Script([BrainReply(tool_calls=[ToolCall("no_such_tool", {"x": 1})]), BrainReply("Sorry.")]))
    await env.bg("do the thing")


@scenario
async def s_non_dict_arguments(env):
    """Arguments that aren't an object: an ERROR result, the call still in the history."""
    env.make(Script([BrainReply(tool_calls=[ToolCall("todo_list", ["x"])]), BrainReply("Fixed.")]))
    await env.bg("list to-dos")


@scenario
async def s_empty_provider_ids(env):
    """OpenAIBrain can return id="" for every call of a batch: both run and both results are sent back."""
    env.make(Script([BrainReply(tool_calls=[ToolCall("todo_list", {}, id=""), ToolCall("goal_list", {}, id="")]),
                     BrainReply("ok")]))
    await env.bg("what do I have going on?")


# -- routing ------------------------------------------------------------------------------------------------
@scenario
async def s_raw_arguments_routed(env):
    """Two tiers: unparseable executor arguments are discarded and the planner redoes the step."""
    env.make(tiers([calls(("goal_list", {}))],
                   [BrainReply(tool_calls=[ToolCall("goal_list", {"_raw": "{oops"})]), BrainReply("Here they are.")]))
    await env.bg("list my goals")


@scenario
async def s_repeated_call_redo_routed(env):
    """Two tiers: an exact repeat of an earlier call is redone by the planner."""
    env.make(tiers([BrainReply("No goals yet.")], [calls(("goal_list", {})), calls(("goal_list", {}))]))
    await env.bg("list my goals")


@scenario
async def s_goal_complete_acceptance(env):
    """A routed goal run: the planner plans, goal_complete runs the acceptance check, which rejects it."""
    s = env.make(tiers([calls(("goal_log_progress", {"text": "plan"})),
                        BrainReply("REJECT: the venue isn't actually booked yet"),
                        calls(("goal_schedule_wake", {"when": "+1d", "reason": "confirm booking"}))],
                       [calls(("goal_step_done", {"step_id": 2})), calls(("goal_complete", {})),
                        BrainReply("done")]))
    gid = create_goal(s.db, "Book venue", ["Book it"])
    s.db.update("goals", gid, autopilot=1, next_wake_at=s.db.clock.now())
    await s.scheduler.goals.run_goal(gid)


@scenario
async def s_demo_brain_goal_run(env):
    """DemoBrain (what ~40 tests run on) advancing a goal by one step."""
    s = env.make(DemoBrain())
    gid = create_goal(s.db, "Two steps", ["first", "second"])
    s.db.update("goals", gid, autopilot=1, next_wake_at=s.db.clock.now())
    await s.scheduler.goals.run_goal(gid)


# -- step cap ---------------------------------------------------------------------------------------------
@scenario
async def s_cap_not_routed(env):
    """The cap without tiers: the loop stops, the result is "" and the run notes the step limit."""
    env.make(Script([calls(("goal_list", {"n": i})) for i in range(5)]), max_steps=2)
    await env.bg("keep going")


@scenario
async def s_cap_routed_with_tools(env):
    """The cap with tiers: the planner gets a last step; its tool calls still run, then the run ends."""
    env.make(tiers([calls(("todo_list", {}))], [calls(("goal_list", {"n": i})) for i in range(2)]), max_steps=2)
    await env.bg("keep going")


@scenario
async def s_cap_workflow(env):
    """The cap inside a workflow step: a RuntimeError, not an empty result."""
    env.make(Script([calls(("goal_list", {"n": i})) for i in range(5)]), max_steps=2)
    await env.bg("Step a: keep going", run_id="wf1-a-cap", on_ctx=in_workflow())


@scenario
async def s_max_steps_zero(env):
    """max_steps=0: no step runs; the legacy loop fails with UnboundLocalError (accepted to differ, see §2.10)."""
    env.make(Script([BrainReply("never")]), max_steps=0)
    await env.bg("anything")


# -- model-call stages --------------------------------------------------------------------------------------
@scenario
async def s_model_retry_after(env):
    """A 503 with Retry-After mid-run: ModelRetry (outside the model node's call) sees the provider's own error,
    waits what it says and calls again; the run goes on."""
    s = env.make(Script([calls(("todo_list", {})), status_error(503, "busy", {"retry-after": "2"}),
                         BrainReply("Done.")]))

    async def sleep(seconds):
        env.recorder.events.append({"ev": "sleep", "seconds": seconds})
    s.agent.pipeline.get("model_retry").sleep = sleep
    await env.bg("check my to-dos")


@scenario
async def s_context_overflow_fails(env):
    """A context-length 400 on the second step: ContextWindow learns the window but can't shrink a background run's
    current turn, so the provider's HTTPStatusError itself ends the run."""
    env.make(Script([calls(("todo_list", {})),
                     status_error(400, "This model's maximum context length is 6144 tokens.")]))
    await env.bg("check my to-dos")


@scenario
async def s_output_limit_retry(env):
    """A reply cut at the output limit: its tool calls never run, the retry's do, both are paid for."""
    env.make(Script([cut("memory_write"), calls(("todo_list", {})), BrainReply("Done.")]))
    await env.bg("tidy up")


@scenario
async def s_output_limit_raise(env):
    """The retry is cut too: a background run fails instead of finishing."""
    env.make(Script([cut(), cut()]))
    await env.bg("add a to-do")


@scenario
async def s_context_budget_compaction(env):
    """Tool results past RUN_TOOL_CHARS: the older one is cleared in place, the next call sees the note."""
    s = env.make(Script([calls(("memory_read", {"file": "a.md"})), calls(("memory_read", {"file": "b.md"})),
                         BrainReply("Read both.")]))
    mem = s.cfg.workspace / "memory"
    (mem / "a.md").write_text("alpha " * 7000, encoding="utf-8")
    (mem / "b.md").write_text("beta " * 6000, encoding="utf-8")
    await env.bg("read my notes")


@scenario
async def s_deferred_promotion(env):
    """Deferred tools: tool_search loads one; a deferred tool called directly runs and is loaded too."""
    env.make(Script([calls(("tool_search", {"query": "select:server_list"})), calls(("server_list", {})),
                     calls(("mail_mute_list", {})), BrainReply("No servers.")]), defer_tools=True)
    await env.bg("check my servers")


@scenario
async def s_loop_forced_stop(env):
    """The same call with the same result: warned at 3, tools stopped at 5 with a forced final answer."""
    env.make(Script([calls(("todo_list", {})) for _ in range(6)] + [BrainReply("Stopping here.")]))
    await env.bg("keep checking my to-dos")


# -- request and step stages ---------------------------------------------------------------------------------
@scenario
async def s_plan_execute_after_tools(env):
    """Plan-and-Execute: after PLAN_AFTER steps the planner (called directly) writes a plan that rides along."""
    plan = BrainReply('{"steps": [{"title": "Look at the lists", "done_when": "seen"}, '
                      '{"title": "Answer", "done_when": "said"}]}')
    env.make(Script([calls(("todo_list", {})), calls(("goal_list", {})), calls(("task_list", {})),
                     calls(("reminder_list", {})), plan, calls(("plan_update", {"step": 1, "status": "done",
                                                                               "note": "looked"})),
                     BrainReply("All lists checked.")]), plan_execute=True)
    await env.bg("go through my lists")


@scenario
async def s_lessons_note(env):
    """A lesson matching the request goes beside it as a system note (index 3)."""
    s = env.make(Script([calls(("todo_list", {})), BrainReply("Two items.")]), reflection=True)
    s.agent.brain.choices = ['{"use": ["1"]}']
    now = s.db.clock.now()
    s.db.insert("experiences", created=now, updated=now, text="Check the to-do list before answering.",
                trigger="todo list items", source="test", outcome="")
    await env.bg("what items are on my todo list")


# -- tools: side effects, approvals, workflow guards ----------------------------------------------------------
@scenario
async def s_parallel_side_effects(env):
    """Three side-effect calls in one batch inside a workflow step: occurrence-numbered idempotency keys."""
    env.make(Script([calls(("todo_add", {"text": "milk"}), ("todo_add", {"text": "milk"}),
                           ("todo_add", {"text": "eggs"})), BrainReply("Added.")]))
    await env.bg("Step a: add milk twice and eggs", run_id="wf1-a-fx", on_ctx=in_workflow())


@scenario
async def s_workflow_stopped_mid_batch(env):
    """The workflow is stopped after the second call of a batch: the third never starts."""
    s = env.make(Script([calls(("todo_add", {"text": "a"}), ("todo_add", {"text": "b"}),
                               ("todo_add", {"text": "c"})), BrainReply("never")]))

    def stop():
        n = s.db.one("SELECT COUNT(*) AS n FROM todos WHERE text IN ('a','b','c')")["n"]
        return "cancelled by the user" if n >= 2 else None
    await env.bg("Step a: add three", run_id="wf1-a-stop", on_ctx=in_workflow(stop))


async def _until_asked(env, task) -> dict:
    s = env.stack
    approval = await s.wait_for(lambda: s.db.one("SELECT * FROM approvals WHERE status='pending'") or task.done())
    assert approval is not True, "the run ended without asking"
    return approval


def _remember():
    return Script([calls(("memory_write", {"content": "- likes green tea"})), BrainReply("Noted.")])


@scenario
async def s_approval_approved(env):
    """An untrusted run's memory_write needs the user's OK; they approve while the run waits."""
    s = env.make(_remember())
    task = asyncio.create_task(env.bg("remember that I like green tea", untrusted=True))
    s.sentinel.decide((await _until_asked(env, task))["id"], True)
    await task


@scenario
async def s_approval_denied(env):
    """The same, declined: the tool result says so and the run goes on."""
    s = env.make(_remember())
    task = asyncio.create_task(env.bg("remember that I like green tea", untrusted=True))
    s.sentinel.decide((await _until_asked(env, task))["id"], False)
    await task


@scenario
async def s_no_asks(env):
    """A run on Wise's own initiative never queues an approval: NOT ALLOWED instead."""
    env.make(_remember())
    await env.bg("look back", untrusted=True, on_ctx=lambda c: setattr(c, "no_asks", True))


@scenario
async def s_cancel_during_approval(env):
    """Cancelled while waiting for approval: CancelledError, no run_end, the approval expires."""
    env.make(_remember())
    task = asyncio.create_task(env.bg("remember that I like green tea", untrusted=True))
    await _until_asked(env, task)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


@scenario
async def s_outer_timeout(env):
    """A workflow-style asyncio.timeout around the run fires while the model is thinking: TimeoutError."""
    env.make(Script([calls(("todo_list", {})), HANG]))
    try:
        async with asyncio.timeout(0.5):
            await env.stack.agent.background("slow one")
    except TimeoutError:
        pass
