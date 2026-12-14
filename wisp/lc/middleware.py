"""The two LangChain middlewares that put Wise's run loop on create_agent's graph. Both are stateless (one graph
serves every run); a run's state is its LoopRun, the graph's context. Async hooks only: background runs are async,
and LangChain refuses a sync-only wrap hook on ainvoke.

WiseLoop
  abefore_model    the top of a legacy loop iteration: after_tools for the batch that just ran, the step cap
                   (§ table below), steps += 1 and before_step. Edits the stages make to the messages (ContextBudget
                   clears old results in place) go back into the state by message id.
  awrap_model_call one step: Agent._step, whole (routing, the executor's redo, after_step, call_sigs), with the model
                   node's `handler` as the innermost call under pipeline.call_model. _step may call it twice (a redo,
                   OutputLimit's retry); LangChain allows that.
WiseTools
  awrap_tool_call  runs the ORIGINAL ToolCall through Agent.execute_tool (approvals, idempotency, tool output),
                   never ToolNode's own invocation. LangGraph starts every call of a batch at once; a gate makes them
                   run one at a time in reply order, as the legacy loop does: idempotency keys are numbered by
                   occurrence, approvals queue one by one, and a call that fails (WorkflowStopped, an uncertain
                   effect) must stop the rest of the batch before it starts. A waiting call that sees a failure
                   just blocks: LangGraph cancels the batch's other tasks when one raises.

Wise's own code (the stages, the step, the tools) runs outside the graph's runnable config (outside_graph), as it
does on the legacy loop: that config holds the run's channels and its LoopRun, and anything a tool or stage spawns
(a parked approval, a hook task, a workflow driver) would otherwise keep them alive for as long as it lives. Only
the model node's own call (`handler`) runs inside it, so LangChain's callbacks still see the model call.

The step cap, as in Agent._native_loop (i = model steps taken so far):
    i <  max_steps                     a step
    i == max_steps, no tiers           workflow step: RuntimeError; otherwise end (the result is "")
    i == max_steps, two tiers          the planner gets the last word (cap_escalated); its tool calls still run
    i >  max_steps (two tiers)         after_tools for that batch, then end
"""
from __future__ import annotations

import asyncio
import contextlib
import copy

from langchain.agents.middleware import AgentMiddleware, hook_config
from langchain_core.messages import AIMessage, RemoveMessage, ToolMessage
from langchain_core.runnables.config import var_child_runnable_config
from langgraph.graph.message import REMOVE_ALL_MESSAGES

from ..agent import STEP_LIMIT
from ..brain import ToolCall
from .convert import IdMap, reply_of, reply_to_ai, to_dicts, to_lc
from .model import BrainChatModel


@contextlib.contextmanager
def outside_graph(config=None):
    """Run the block with `config` as the current LangChain runnable config (None: none at all, as on the legacy
    loop). The graph's config carries `__pregel_*` (its channels, the runtime and so the LoopRun) and, when the graph
    runs inside another one, the parent's checkpointer and namespace: a task spawned in the block copies whatever is
    current, and a graph started in it would nest into the parent's."""
    token = var_child_runnable_config.set(config)
    try:
        yield
    finally:
        var_child_runnable_config.reset(token)


class WiseLoop(AgentMiddleware):

    @hook_config(can_jump_to=["end"])
    async def abefore_model(self, state, runtime):
        r = runtime.context
        a, ctx, msgs = r.agent, r.ctx, state["messages"]
        before = to_dicts(msgs, r.idmap)
        d = copy.deepcopy(before)
        if msgs and isinstance(msgs[-1], ToolMessage):  # the previous step's batch just ran
            with outside_graph():
                await a.pipeline.after_tools(ctx, d)
        if r.i > r.max_steps:
            stop = True  # two tiers: the planner's last step and its tools have run
        elif r.i == r.max_steps and not r.routed:
            if ctx.workflow is not None:
                raise RuntimeError(STEP_LIMIT)
            stop = True
        else:
            stop = False
            if r.i == r.max_steps:
                ctx.cap_escalated, ctx.escalate = True, "step limit reached"  # planner gets the last word
            ctx.steps += 1
            with outside_graph():
                a.pipeline.before_step(ctx, d)
        update = {}
        if d != before:
            update["messages"] = _write_back(msgs, before, d, r.idmap)
        if stop:
            update["jump_to"] = "end"
        return update or None

    async def awrap_model_call(self, request, handler):
        r = request.runtime.context
        if request.system_message is not None:  # create_agent got a system_prompt: indexes 0-2 would shift
            raise RuntimeError("the Wise loop graph must not have a system_prompt")
        dicts = to_dicts(request.messages, r.idmap)
        node_config = var_child_runnable_config.get()

        async def via_graph(call):
            # The model node makes the call; the brain gets exactly `call` (see BrainChatModel).
            with outside_graph(node_config):
                response = await handler(request.override(
                    model=BrainChatModel(brain=call.brain), messages=to_lc(call.messages, IdMap()), tools=[],
                    model_settings={"wise_call": call}))
            return reply_of(response.result[-1])

        with outside_graph():
            reply = await r.agent._step(r.ctx, dicts + r.agent.pipeline.tail_notes(r.ctx), goal_run=r.goal_run,
                                        first=r.i == 0, innermost=via_graph)
        r.i += 1
        r.last_reply = reply
        return reply_to_ai(reply, r.idmap)  # after_step may have replaced or edited the reply: this is the final one


class WiseTools(AgentMiddleware):

    async def awrap_tool_call(self, request, handler):
        r = request.runtime.context
        cid = request.tool_call["id"]
        ai = next(m for m in reversed(request.state["messages"]) if isinstance(m, AIMessage))
        ids = [c["id"] for c in ai.tool_calls]
        k = ids.index(cid)
        call = _original(ai, k, r.idmap)
        async with r.cond:
            await r.cond.wait_for(lambda: r.failed or all(e in r.done for e in ids[:k]))
            blocked = r.failed
        if blocked:
            await asyncio.Event().wait()  # never start after a failure; LangGraph cancels this task
        try:
            with outside_graph():
                result = await r.agent.execute_tool(r.ctx, call.name, call.arguments, approval_thread=None)
                r.agent.hooks.emit("tool_result", ctx=r.ctx, name=call.name, args=call.arguments, result=result)
        except BaseException:
            async with r.cond:
                r.failed = True
                r.cond.notify_all()
            raise
        async with r.cond:
            r.done.add(cid)
            r.cond.notify_all()
        return ToolMessage(content=result, tool_call_id=cid, name=call.name)


def _original(ai: AIMessage, k: int, idmap: IdMap) -> ToolCall:
    """The k-th ToolCall as the brain returned it (exact name, arguments and id)."""
    meta = ai.response_metadata or {}
    if "wise_reply" in meta:
        return reply_of(ai).tool_calls[k]
    c = ai.tool_calls[k]  # a message rebuilt from a dict (no reply attached): its parsed arguments
    return ToolCall(c["name"], c["args"], idmap.to_wise(c["id"]))


def _write_back(msgs, before: list[dict], after: list[dict], idmap: IdMap) -> list:
    """State updates for messages a stage edited: replace changed ones by id (same position, same LangGraph tool-call
    ids), or rebuild the whole list when one was added or removed."""
    if len(after) != len(before):
        return [RemoveMessage(id=REMOVE_ALL_MESSAGES), *to_lc(after, idmap)]
    out = []
    for old, was, now in zip(msgs, before, after):
        if was == now:
            continue
        new = to_lc([now], idmap)[0]
        if isinstance(new, ToolMessage) and isinstance(old, ToolMessage) \
                and idmap.to_wise(old.tool_call_id) == (now.get("tool_call_id") or ""):
            new.tool_call_id = old.tool_call_id
        elif isinstance(new, AIMessage) and isinstance(old, AIMessage) \
                and [idmap.to_wise(c["id"]) for c in old.tool_calls] == [tc.get("id") or ""
                                                                        for tc in now.get("tool_calls") or []]:
            new.tool_calls = [{**c, "id": o["id"]} for c, o in zip(new.tool_calls, old.tool_calls)]
        new.id = old.id
        out.append(new)
    return out
