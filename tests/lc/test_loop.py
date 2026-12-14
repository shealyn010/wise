"""background() on the LangGraph loop (wisp/lc): the model node really makes each step's call, tools run one at a
time in reply order and a failure stops the rest of the batch, the step cap works as in the legacy loop, cancellation
cleans up the same way, a workflow step's graph stays out of the workflow's own graph (no checkpoints, no resumed
state, no runnable config in what Wise spawns), the history keeps the arguments as sent, LangChain's LLM cache is never
used, graphs are cached, and LangSmith never gets the prompts unless asked to."""
import asyncio
import gc
import json
import sqlite3
import time
import weakref

import pytest
from langchain.agents.middleware.model_call_limit import ModelCallLimitExceededError
from langchain_core.runnables.config import var_child_runnable_config
from langgraph.errors import GraphRecursionError

from conftest import ScriptedBrain, Stack, calls
from test_workflows import StepBrain, done, nodes
from wisp import computer
from wisp.brain import BrainReply, RoutedBrain, ToolCall
from wisp.clock import SimClock
from wisp.config import Config
from wisp.lc import loop as lc_loop
from wisp.lc.model import BrainChatModel
from wisp.lc.run import LoopRun
from wisp.tools import TOOLS, create_goal

# These tests pick their loop themselves (Config(langgraph_loop=...)) or run none: once, whatever --loop says.
pytestmark = pytest.mark.parametrize("wise_loop", ["langgraph"], indirect=True)

USAGE = {"prompt_tokens": 100, "completion_tokens": 10}


class Tier(ScriptedBrain):
    def __init__(self, name, replies=()):
        super().__init__(replies)
        self.name = self.label = name

    async def complete(self, messages, tools):
        r = await super().complete(messages, tools)
        r.usage = r.usage or dict(USAGE)
        return r


def make(tmp_path, brain, langgraph=True, clock=None, **cfg) -> Stack:
    base = dict(data_dir=tmp_path, scheduler_enabled=False, allow_private_egress=False, plan_execute=False,
                reflection=False, defer_tools=False, langgraph_loop=langgraph)
    return Stack(Config(**{**base, **cfg}), brain, clock=clock)


async def run(s: Stack, instruction="go", **kw):
    """background(); returns (final, ctx, exception)."""
    seen = []
    try:
        final, ctx = await s.agent.background(instruction, on_ctx=seen.append, **kw)
        return final, ctx, None
    except Exception as e:
        return None, seen[0], e


def in_workflow(ctx):
    ctx.workflow, ctx.source = (1, "a"), "workflow #1 step a"


@pytest.fixture
def node_calls(monkeypatch):
    """Every call the graph's model node made (BrainChatModel._agenerate), by role."""
    seen = []
    original = BrainChatModel._agenerate

    async def counted(self, messages, stop=None, run_manager=None, **kw):
        seen.append(kw["wise_call"].role)
        return await original(self, messages, stop=stop, run_manager=run_manager, **kw)
    monkeypatch.setattr(BrainChatModel, "_agenerate", counted)
    return seen


# -- the model node ----------------------------------------------------------------------------------------------
async def test_every_step_goes_through_the_model_node(tmp_path, node_calls):
    brain = Tier("t", [calls(("todo_list", {})), BrainReply("done")])
    s = make(tmp_path, brain)
    final, ctx, err = await run(s)
    assert (final, err, ctx.steps) == ("done", None, 2)
    assert node_calls == ["single", "single"] and len(brain.seen) == 2
    assert brain.seen[1][-1] == {"role": "tool", "tool_call_id": brain.seen[1][-2]["tool_calls"][0]["id"],
                                 "name": "todo_list", "content": brain.seen[1][-1]["content"]}


async def test_routed_goal_run_rows_and_tokens(tmp_path, node_calls):
    """test_routing's goal case on this loop: the planner plans, the executor works; same usage rows and tokens."""
    clock = SimClock(time.mktime((2030, 7, 1, 9, 0, 0, 0, 0, -1)))
    planner = Tier("planner", [calls(("goal_log_progress", {"text": "plan: start with step 1"}))])
    executor = Tier("executor", [calls(("goal_schedule_wake", {"when": "+1d"})), BrainReply("done")])
    s = make(tmp_path, RoutedBrain(planner, executor), clock=clock)
    gid = create_goal(s.db, "G", ["a"])
    s.db.update("goals", gid, autopilot=1, next_wake_at=clock.now())
    await s.scheduler.run_due()
    rows = s.db.all("SELECT role, reason FROM brain_usage ORDER BY id")
    assert [(r["role"], r["reason"]) for r in rows] == [("planner", "plan"), ("executor", ""), ("executor", "")]
    assert s.db.get("goal_runs", 1)["tokens"] == 330
    assert node_calls == ["planner", "executor", "executor"]


async def test_discarded_executor_reply_and_the_redo_both_go_through_the_node(tmp_path, node_calls):
    executor = Tier("executor", [BrainReply(tool_calls=[ToolCall("goal_list", {"_raw": "{oops"})]),
                                 BrainReply("Here they are.")])
    planner = Tier("planner", [calls(("goal_list", {}))])
    s = make(tmp_path, RoutedBrain(planner, executor))
    final, ctx, err = await run(s, "list my goals")
    assert final == "Here they are." and ctx.steps == 2
    assert node_calls == ["executor", "planner", "executor"]  # the handler ran twice in the first step
    assert s.db.one("SELECT COUNT(*) n FROM activity WHERE kind='tool'")["n"] == 1  # only the planner's call ran


# -- the tool gate -----------------------------------------------------------------------------------------------
def fake_tools(s: Stack, slow=(), fail=None):
    """Replace execute_tool: records start/end, sleeps for `slow` calls, raises LookupError on `fail`."""
    log = []

    async def execute_tool(ctx, name, args, approval_thread=None):
        n = args["n"]
        log.append(("start", n))
        await asyncio.sleep(0.05 if n in slow else 0)
        if n == fail:
            log.append(("raise", n))
            raise LookupError(f"call {n} failed")
        log.append(("end", n))
        return f"r{n}"
    s.agent.execute_tool = execute_tool
    return log


def batch(*ns):
    return calls(*[("todo_list", {"n": n}) for n in ns])


async def test_a_slow_first_call_still_finishes_first(tmp_path):
    brain = Tier("t", [batch(0, 1, 2, 3), BrainReply("ok")])
    s = make(tmp_path, brain)
    log = fake_tools(s, slow={0, 2})
    final, ctx, err = await run(s)
    assert err is None and final == "ok"
    assert log == [(k, n) for n in range(4) for k in ("start", "end")]
    assert [m["content"] for m in brain.seen[1] if m["role"] == "tool"] == ["r0", "r1", "r2", "r3"]


async def test_a_failure_mid_batch_stops_the_rest_and_keeps_its_exception(tmp_path):
    brain = Tier("t", [batch(0, 1, 2, 3), BrainReply("never")])
    s = make(tmp_path, brain)
    log = fake_tools(s, slow={0}, fail=1)
    final, ctx, err = await run(s)
    assert isinstance(err, LookupError) and str(err) == "call 1 failed"
    assert log == [("start", 0), ("end", 0), ("start", 1), ("raise", 1)]  # 2 and 3 never started
    await asyncio.sleep(0.1)
    assert ("start", 2) not in log and len(brain.seen) == 1
    assert ctx.problems == ["the run failed: LookupError: call 1 failed"]


async def test_side_effect_keys_are_numbered_as_in_the_legacy_loop(tmp_path):
    """Four side-effect calls in one batch of a workflow step: the same occurrence-numbered keys on both loops."""
    got = {}
    for langgraph in (False, True):
        brain = Tier("t", [calls(("todo_add", {"text": "milk"}), ("todo_add", {"text": "milk"}),
                                 ("todo_add", {"text": "eggs"}), ("todo_add", {"text": "milk"})), BrainReply("Added.")])
        s = make(tmp_path / str(langgraph), brain, langgraph=langgraph)
        final, ctx = await s.agent.background("Step a: add things", run_id=f"wf1-a-{langgraph}", on_ctx=in_workflow)
        assert final == "Added."
        rows = s.db.all("SELECT key, tool, result, status FROM side_effects ORDER BY id")
        got[langgraph] = (sorted(ctx.effect_counts.values()), [tuple(r.values()) for r in rows],
                          [t["text"] for t in s.db.all("SELECT text FROM todos ORDER BY id")])
    assert got[True] == got[False]
    assert got[True][0] == [1, 3] and len(got[True][1]) == 4 and got[True][2][-4:] == ["milk", "milk", "eggs", "milk"]


# -- the step cap ------------------------------------------------------------------------------------------------
def never_done(n=8):
    return [calls(("goal_list", {"n": i})) for i in range(n)]


async def test_cap_without_tiers(tmp_path):
    brain = Tier("t", never_done())
    s = make(tmp_path, brain, max_steps=2)
    final, ctx, err = await run(s)
    assert (final, err, ctx.steps, len(brain.seen)) == ("", None, 2, 2)
    assert ctx.problems == ["hit the step limit before finishing"] and not ctx.cap_escalated


async def test_cap_in_a_workflow_step(tmp_path):
    brain = Tier("t", never_done())
    s = make(tmp_path, brain, max_steps=2)
    seen = []

    def setup(ctx):
        in_workflow(ctx)
        seen.append(ctx)
    with pytest.raises(RuntimeError, match="workflow step reached its step limit"):
        await s.agent.background("Step a: go", run_id="wf1-a-cap", on_ctx=setup)
    assert seen[0].steps == 2 and len(brain.seen) == 2


async def test_cap_with_tiers_gives_the_planner_a_last_step_whose_tools_run(tmp_path):
    planner = Tier("planner", [calls(("todo_list", {}))])
    executor = Tier("executor", never_done())
    s = make(tmp_path, RoutedBrain(planner, executor), max_steps=2)
    final, ctx, err = await run(s)
    assert (final, err, ctx.steps) == ("", None, 3)
    assert ctx.cap_escalated and len(planner.seen) == 1 and len(executor.seen) == 2
    ran = s.db.one("SELECT COUNT(*) n FROM activity WHERE kind='tool' AND summary LIKE '%todo_list%'")["n"]
    assert ran == 1  # the planner's last call still ran
    assert ctx.problems == ["hit the step limit before finishing"]


async def test_cap_with_tiers_planner_answers(tmp_path):
    planner = Tier("planner", [BrainReply("Here is where things stand.")])
    s = make(tmp_path, RoutedBrain(planner, Tier("executor", never_done())), max_steps=2)
    final, ctx, err = await run(s)
    assert (final, err, ctx.steps, ctx.problems) == ("Here is where things stand.", None, 3, [])


async def test_max_steps_zero(tmp_path):
    s = make(tmp_path, Tier("t", [BrainReply("never")]), max_steps=0)
    final, ctx, err = await run(s)
    assert isinstance(err, RuntimeError) and str(err) == "no model step ran"  # legacy: UnboundLocalError
    assert ctx.steps == 0 and ctx.problems == ["the run failed: RuntimeError: no model step ran"]


async def test_max_steps_zero_with_tiers_runs_the_planner_once(tmp_path):
    planner = Tier("planner", [BrainReply("Planner only.")])
    s = make(tmp_path, RoutedBrain(planner, Tier("executor")), max_steps=0)
    final, ctx, err = await run(s)
    assert (final, err, ctx.steps, ctx.cap_escalated) == ("Planner only.", None, 1, True)


@pytest.mark.parametrize("max_steps", [1, 5, 25])
async def test_langgraph_limits_never_fire_before_the_cap(tmp_path, max_steps):
    """Every step uses tools, through the planner's extra step: neither the recursion limit nor the call limit
    may end the run first."""
    planner = Tier("planner", [calls(("todo_list", {}))])
    executor = Tier("executor", never_done(max_steps + 2))
    s = make(tmp_path, RoutedBrain(planner, executor), max_steps=max_steps)
    final, ctx, err = await run(s)
    assert not isinstance(err, (GraphRecursionError, ModelCallLimitExceededError)), err
    assert err is None and ctx.steps == max_steps + 1 and ctx.problems == ["hit the step limit before finishing"]


# -- stages that edit the run's messages ---------------------------------------------------------------------------
async def test_compaction_is_written_back_and_stays(tmp_path):
    brain = Tier("t", [calls(("memory_read", {"file": "a.md"})), calls(("memory_read", {"file": "b.md"})),
                       calls(("todo_list", {})), BrainReply("Read both.")])
    s = make(tmp_path, brain)
    mem = s.cfg.workspace / "memory"
    (mem / "a.md").write_text("alpha " * 7000, encoding="utf-8")
    (mem / "b.md").write_text("beta " * 6000, encoding="utf-8")
    final, ctx, err = await run(s, "read my notes")
    assert err is None and final == "Read both."
    first = [m for m in brain.seen[2] if m["role"] == "tool"][0]
    assert first["content"].startswith("[Earlier result of memory_read") and first["tool_call_id"] in ctx.cleared
    assert [m for m in brain.seen[3] if m["role"] == "tool"][0] == first  # still cleared a step later


# -- cancellation --------------------------------------------------------------------------------------------------
async def test_cancel_while_waiting_for_approval_cleans_up(tmp_path):
    brain = Tier("t", [calls(("memory_write", {"content": "- likes green tea"})), BrainReply("Noted.")])
    s = make(tmp_path, brain)
    ended, holder = [], []
    s.agent._end_run = lambda *a, **k: ended.append(a)

    def hold_desktop(ctx):
        holder.append(ctx)
        computer._lease.update(owner=ctx.run_id, label="test", last=time.monotonic())
    task = asyncio.create_task(s.agent.background("remember that I like green tea", untrusted=True,
                                                  on_ctx=hold_desktop))
    approval = await s.pending_approval()
    assert s.agent._active == 1
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert ended == [] and s.agent._active == 0 and s.agent.status == "Idle"
    assert computer._lease["owner"] is None
    assert s.db.get("approvals", approval["id"])["status"] == "expired"


async def test_outer_timeout_comes_out_as_timeout(tmp_path):
    class Hang(Tier):
        async def complete(self, messages, tools):
            if self.seen:
                await asyncio.Event().wait()
            return await super().complete(messages, tools)
    s = make(tmp_path, Hang("t", [calls(("todo_list", {}))]))
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.5):
            await s.agent.background("slow one")
    assert s.agent._active == 0


async def test_a_cancelled_error_raised_inside_a_tool_comes_out_as_cancelled_error(tmp_path):
    """Not a cancellation of the run (the tool awaited a future someone else cancelled): LangGraph turns it into
    NodeCancelledError, an Exception; it must reach background() as the CancelledError the legacy loop lets through
    (no run_end, no 'the run failed' problem), with one or more calls in the batch."""
    got = {}
    for langgraph in (False, True):
        for batch_of in (1, 2):
            brain = Tier("t", [batch(*range(batch_of)), BrainReply("never")])
            s = make(tmp_path / f"{langgraph}{batch_of}", brain, langgraph=langgraph)
            ended = []
            s.agent._end_run = lambda *a, **k: ended.append(a)

            async def execute_tool(ctx, name, args, approval_thread=None):
                f = asyncio.get_running_loop().create_future()
                f.cancel()
                await f
            s.agent.execute_tool = execute_tool
            seen = []
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(s.agent.background("go", on_ctx=seen.append), 5)
            got[langgraph, batch_of] = (len(brain.seen), ended, seen[0].problems, s.agent._active)
    assert got[True, 1] == got[False, 1] == (1, [], [], 0)
    assert got[True, 2] == got[False, 2]


# -- isolation from an enclosing graph -----------------------------------------------------------------------------
# A workflow step's background() runs inside a node of the workflow engine's own LangGraph graph (checkpointed in
# workflows.sqlite). The step's graph must not become a subgraph of it: no checkpoints of its own, no resuming the
# dead process's state after a restart, no runnable config reaching what Wise's code spawns.
def wf_stack(tmp_path, brain, langgraph):
    return Stack(Config(data_dir=tmp_path, scheduler_enabled=False, allow_private_egress=False, plan_execute=False,
                        reflection=False, defer_tools=False, langgraph_loop=langgraph), brain=brain)


@pytest.mark.parametrize("langgraph", [False, True])
async def test_a_workflow_step_writes_no_checkpoints_of_its_own(tmp_path, langgraph):
    brain = StepBrain(scripts={"a": [calls(("todo_list", {})), BrainReply("done a")]})
    s = wf_stack(tmp_path, brain, langgraph)
    eng = s.agent.workflows
    try:
        wid = eng.create("t", nodes("a", "b<a"))
        assert (await done(eng, wid))["status"] == "done"
    finally:
        await eng.close()
    with sqlite3.connect(eng.path) as db:
        namespaces = {ns for (ns,) in db.execute("SELECT DISTINCT checkpoint_ns FROM checkpoints")}
        writes = {ns for (ns,) in db.execute("SELECT DISTINCT checkpoint_ns FROM writes")}
        raw = b"".join(bytes(v) for (v,) in db.execute("SELECT checkpoint FROM checkpoints UNION ALL "
                                                       "SELECT value FROM writes"))
    assert namespaces == {""} and writes <= {""}  # only the workflow's own graph
    assert b"wise_reply" not in raw and b"todo_list" not in raw  # the step's messages never reach the file


async def test_a_step_resumed_after_a_restart_runs_again_from_the_top(tmp_path):
    """Step a makes one tool call, then Wisp closes during its second model call. In the new process the step starts
    over, as on the legacy loop: the brain gets the fresh prompt, ctx.steps counts from 1."""
    async def scenario(tmp, langgraph):
        hanging = asyncio.Event()

        class Hang(StepBrain):
            async def complete(self, messages, tools):
                if any(m["role"] == "tool" for m in messages):
                    hanging.set()
                    await asyncio.Event().wait()  # the second call of step a: never answers
                return await super().complete(messages, tools)
        first = wf_stack(tmp, Hang(scripts={"a": [calls(("todo_list", {})), BrainReply("never")]}), langgraph)
        eng = first.agent.workflows
        wid = eng.create("r", nodes("a"))
        await asyncio.wait_for(hanging.wait(), 5)
        await eng.close()  # Wisp closes mid-step
        brain = StepBrain(scripts={"a": [calls(("todo_list", {})), BrainReply("done again")]})
        second = wf_stack(tmp, brain, langgraph)
        steps = []
        step = second.agent._step

        async def spy(ctx, messages, **kw):
            steps.append(ctx.steps)
            return await step(ctx, messages, **kw)
        second.agent._step = spy
        eng2 = second.agent.workflows
        try:
            await eng2.resume_all()
            wf = await done(eng2, wid)
            node = eng2.node(wid, "a")
        finally:
            await eng2.close()
        return (wf["status"], node["status"], node.get("result"), steps,
                [[(m["role"], m.get("content")) for m in call] for call in brain.seen["a"]])

    legacy = await scenario(tmp_path / "legacy", False)
    langgraph = await scenario(tmp_path / "langgraph", True)
    assert langgraph == legacy
    assert legacy[:2] == ("done", "done") and legacy[3] == [1, 2]
    assert [role for role, _ in legacy[4][0]] == ["system", "system", "user"]  # fresh, not the dead run's history


async def test_wise_code_runs_outside_the_graphs_runnable_config(tmp_path, monkeypatch):
    """What a tool or hook spawns must not carry the graph's runnable config (its `__pregel_*` channels, the
    runtime and so the LoopRun): a parked approval or a hook task can outlive the run by hours."""
    runs = []

    class Tracked(LoopRun):
        def __init__(self, *args, **kw):
            super().__init__(*args, **kw)
            runs.append(weakref.ref(self))
    monkeypatch.setattr(lc_loop, "LoopRun", Tracked)
    s = make(tmp_path, Tier("t", [calls(("todo_list", {})), BrainReply("ok")]))
    configs, release = {}, asyncio.Event()

    async def lingering():
        configs["spawned"] = var_child_runnable_config.get()
        await release.wait()
    execute_tool = s.agent.execute_tool

    async def spawning(ctx, name, args, approval_thread=None):
        configs["tool"] = var_child_runnable_config.get()
        task = asyncio.create_task(lingering())
        await asyncio.sleep(0)
        configs["task"] = task
        return await execute_tool(ctx, name, args, approval_thread)
    s.agent.execute_tool = spawning
    s.agent.hooks.on("tool_result", lambda **kw: configs.setdefault("hook", var_child_runnable_config.get()))
    final, ctx, err = await run(s)
    assert (final, err) == ("ok", None)
    await asyncio.sleep(0.05)
    gc.collect()
    assert {k: configs[k] for k in ("tool", "spawned", "hook")} == {"tool": None, "spawned": None, "hook": None}
    assert runs and all(r() is None for r in runs)  # the finished run is gone while the spawned task lives on
    release.set()
    await configs["task"]


async def test_a_tool_that_edits_its_arguments_does_not_rewrite_the_history(tmp_path):
    """The assistant turn is serialised when the step ends, before any tool runs (the legacy loop appends it then):
    the next step sees the arguments as the model sent them, on both loops."""
    seen = {}
    for langgraph in (False, True):
        brain = Tier("t", [BrainReply(tool_calls=[ToolCall("todo_list", {"n": 1}, id="call_1")]), BrainReply("ok")])
        s = make(tmp_path / str(langgraph), brain, langgraph=langgraph)
        execute_tool = s.agent.execute_tool

        async def normalising(ctx, name, args, approval_thread=None):
            args["normalised"] = True  # a tool that fills in its defaults in place
            return await execute_tool(ctx, name, args, approval_thread)
        s.agent.execute_tool = normalising
        final, ctx, err = await run(s)
        assert (final, err) == ("ok", None)
        seen[langgraph] = json.dumps(brain.seen[1], ensure_ascii=False)
    assert seen[True] == seen[False]
    assert '"arguments": "{\\"n\\": 1}"' in seen[True]


async def test_langchains_global_llm_cache_is_never_consulted(tmp_path):
    """A cache hit would skip the brain, its usage and trace rows, and hand two steps one BrainReply."""
    from langchain_core.caches import InMemoryCache
    from langchain_core.globals import get_llm_cache, set_llm_cache
    cache, before = InMemoryCache(), get_llm_cache()
    set_llm_cache(cache)
    try:
        brain = Tier("t", [BrainReply("one"), BrainReply("two")])
        s = make(tmp_path, brain)
        assert (await run(s, "same"))[0] == "one" and (await run(s, "same"))[0] == "two"
    finally:
        set_llm_cache(before)
    assert len(brain.seen) == 2 and not cache._cache


# -- graph cache ---------------------------------------------------------------------------------------------------
async def test_the_graph_is_built_once_and_rebuilt_when_tools_change(tmp_path):
    s = make(tmp_path, Tier("t", [BrainReply("one"), BrainReply("two"), BrainReply("three")]))
    await run(s)
    graph = lc_loop.graph_for(s.agent)
    await run(s)
    assert lc_loop.graph_for(s.agent) is graph and len(s.agent._lc_graphs) == 1
    s.agent.tools = {n: t for n, t in TOOLS.items() if n != "weather"}  # e.g. a tool went away
    final, _ctx, err = await run(s)
    assert final == "three" and lc_loop.graph_for(s.agent) is not graph and len(s.agent._lc_graphs) == 2
    s.agent.tools = TOOLS
    assert lc_loop.graph_for(s.agent) is graph
    s.cfg.max_steps += 1
    assert lc_loop.graph_for(s.agent) is not graph  # the call-limit backstop depends on it


# -- tracing guard -------------------------------------------------------------------------------------------------
@pytest.fixture
def langsmith_env(monkeypatch):
    from langsmith import utils
    # wisp/workflows.py sets these to "false" at import (its own guard); a user's environment could turn them on.
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setenv("LANGCHAIN_TRACING_V2", "true")
    monkeypatch.setenv("LANGSMITH_API_KEY", "lsv2-test-not-a-key")
    monkeypatch.setenv("LANGSMITH_ENDPOINT", "http://127.0.0.1:9")
    monkeypatch.delenv("WISP_LC_TRACE", raising=False)
    utils.get_env_var.cache_clear()
    yield
    utils.get_env_var.cache_clear()


async def test_no_langsmith_tracer_without_opt_in(tmp_path, monkeypatch, langsmith_env):
    from langchain_core.tracers.context import _tracing_v2_is_enabled
    from langchain_core.tracers.langchain import LangChainTracer
    assert _tracing_v2_is_enabled()  # the environment alone would trace this process
    seen = []
    original = BrainChatModel._agenerate

    async def inspect(self, messages, stop=None, run_manager=None, **kw):
        seen.append((_tracing_v2_is_enabled(), [type(h) for h in (run_manager.handlers if run_manager else [])]))
        return await original(self, messages, stop=stop, run_manager=run_manager, **kw)
    monkeypatch.setattr(BrainChatModel, "_agenerate", inspect)
    s = make(tmp_path, Tier("t", [BrainReply("private answer")]))
    final, _ctx, err = await run(s, "something private")
    assert final == "private answer" and err is None
    assert seen and all(enabled is False and LangChainTracer not in handlers for enabled, handlers in seen)


def test_tracing_on_without_a_way_to_switch_it_off_refuses(monkeypatch, langsmith_env):
    import sys
    monkeypatch.setitem(sys.modules, "langsmith.run_helpers", None)  # as if the import path were gone
    with pytest.raises(RuntimeError, match="prompts are private"):
        lc_loop.no_tracing()
    for k in lc_loop.TRACE_ENV:
        monkeypatch.delenv(k, raising=False)
    with lc_loop.no_tracing():  # tracing not asked for: nothing to switch off
        pass
