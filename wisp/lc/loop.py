"""run_loop: background()'s step loop on create_agent's graph (WISP_LANGGRAPH_LOOP=1), and the graph it runs.

The graph is LangChain's create_agent with three middlewares, in this order:
  1. ModelCallLimitMiddleware(run_limit=max_steps + 2, exit_behavior="error"): LangChain's own backstop. Wise steps
     at most max_steps + 1 times (two tiers at the cap), so it only fires on a bug, and then into the normal error
     path. First, so its before_model runs before WiseLoop's (a jump from the second one still works).
  2. WiseLoop: the step cap and the step stages, and the step itself (wisp/lc/middleware.py).
  3. WiseTools: tools one at a time through Agent.execute_tool.

The tools registered with create_agent only make the tools node exist: they never run (WiseTools never calls the
node's handler) and never decide which tools a model sees (Agent._think does). No store or system_prompt: a run's
messages start as background() built them, indexes 0-2 in place. Never a checkpointer, even inside a workflow step,
whose background() runs in a node of the workflow's own checkpointed graph: `checkpointer=False` (LangGraph's None
means "the parent's") and a run started outside any runnable config (outside_graph), so the step's graph is not a
subgraph. Otherwise every superstep's messages (prompt, memory, tool results) would land in workflows.sqlite, and a
restarted step would resume the dead process's graph instead of running again from the top as the legacy loop
does. Built-ins left out on purpose: ModelRetryMiddleware (ignores Retry-After), ToolSearchMiddleware (no promotion
on a direct call), Summarization/ContextEditing (rewrite history; ContextWindow and ContextBudget have Wise's rules),
HumanInTheLoopMiddleware (needs a checkpointer; background approvals wait inside the tool), ToolErrorMiddleware
(would swallow WorkflowStopped), and `max_concurrency=1` (it leaks into child runnables; the gate is per batch).

Tracing: LangSmith would send every prompt, and prompts are private. Its tracer is switched off around the run
unless WISP_LC_TRACE=1."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os

from langchain.agents import create_agent
from langchain.agents.middleware import ModelCallLimitMiddleware
from langchain_core.tools import StructuredTool
from langgraph.errors import NodeCancelledError

from ..brain import BrainReply
from .convert import to_lc
from .middleware import WiseLoop, WiseTools, outside_graph
from .model import BrainChatModel
from .run import LoopRun

log = logging.getLogger(__name__)
TRACE_ENV = ("LANGSMITH_TRACING", "LANGCHAIN_TRACING_V2", "LANGSMITH_TRACING_V2", "LANGCHAIN_TRACING")
GRAPHS_KEPT = 8  # graphs cached per agent (one per tool set and step limit; they rarely change)


async def _unreachable(**kwargs):
    raise AssertionError("Wise tools run through WiseTools (Agent.execute_tool), never through ToolNode")


def recursion_limit(max_steps: int) -> int:
    """LangGraph counts every node it runs: per step two before_model nodes, the model node, ModelCallLimit's
    after_model and the tools node; 6 per step plus room leaves the limit to Wise's own cap."""
    return 6 * (max_steps + 2) + 10


def graph_for(agent):
    """The compiled graph for this agent's tools and step limit, built once and reused (it holds no run state)."""
    key = (tuple(sorted(agent.tools)), agent.cfg.max_steps)
    graphs = getattr(agent, "_lc_graphs", None)
    if graphs is None:
        graphs = agent._lc_graphs = {}
    if key not in graphs:
        if len(graphs) >= GRAPHS_KEPT:
            graphs.clear()
        tools = [StructuredTool.from_function(coroutine=_unreachable, name=n, description=t.description or n,
                                              args_schema=t.schema()["function"]["parameters"])
                 for n, t in agent.tools.items()]
        if not tools:  # the tools node must exist; _think never offers this one
            tools = [StructuredTool.from_function(coroutine=_unreachable, name="_wisp_noop", description="unused",
                                                  args_schema={"type": "object", "properties": {}})]
        graphs[key] = create_agent(
            BrainChatModel(brain=agent.brain), tools=tools, system_prompt=None, context_schema=LoopRun,
            checkpointer=False,
            middleware=[ModelCallLimitMiddleware(run_limit=agent.cfg.max_steps + 2, exit_behavior="error"),
                        WiseLoop(), WiseTools()])
    return graphs[key]


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in ("1", "true", "yes", "on")


def no_tracing():
    """LangSmith's tracer off for the run, unless WISP_LC_TRACE=1 (opt in). Off even when no tracing variable is
    set: whatever way tracing gets turned on later, prompts don't leave."""
    if os.environ.get("WISP_LC_TRACE") == "1":
        return contextlib.nullcontext()
    try:
        from langsmith.run_helpers import tracing_context
    except ImportError:
        if any(_truthy(os.environ.get(k)) for k in TRACE_ENV):
            log.warning("LangSmith tracing is on but tracing_context is missing: not running the LangGraph loop")
            raise RuntimeError("LangSmith tracing is on and can't be switched off for this run; prompts are private "
                               "(unset the tracing variables, or set WISP_LC_TRACE=1 to send them)")
        return contextlib.nullcontext()
    return tracing_context(enabled=False)


async def run_loop(agent, ctx, messages: list[dict], goal_run: bool) -> tuple[str, BrainReply]:
    """background()'s loop: returns (final, last reply) like Agent._native_loop. The result comes from the last
    reply Wise accepted, never from the graph's last message.
    A CancelledError raised inside a node (not a cancellation of this run: say a tool awaited a future someone else
    cancelled) comes out of LangGraph as NodeCancelledError, an Exception; it goes back to CancelledError, which is
    what the legacy loop lets through to background()."""
    r = LoopRun(agent, ctx, goal_run, agent.cfg.max_steps, agent.routed)
    graph = graph_for(agent)
    try:
        with no_tracing(), outside_graph():
            await graph.ainvoke({"messages": to_lc(messages, r.idmap)},
                                config={"recursion_limit": recursion_limit(r.max_steps), "callbacks": []}, context=r)
    except NodeCancelledError as e:
        raise asyncio.CancelledError(*getattr(e.__cause__, "args", ())) from e
    if r.last_reply is None:
        raise RuntimeError("no model step ran")  # max_steps=0 without tiers (the legacy loop: UnboundLocalError)
    reply = r.last_reply
    return ("" if reply.tool_calls else reply.content), reply
