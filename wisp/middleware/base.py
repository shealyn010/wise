"""Middleware: the stages of a run, each in its own module (the layout follows bytedance/deer-flow's agent
middlewares, adapted to Wise's own loop instead of LangGraph).

A run (chat or background) goes request -> steps -> end. Each step builds the prompt, calls the model, then runs the
tools the model asked for. A middleware hooks into those stages; any method it doesn't override does nothing:

    setup(agent)                         once, when the agent is built (subscribe to HookManager events here)
    await on_request(ctx, request)       a new request starts; may return a system note shown beside it
    before_step(ctx, messages)           before each step: may edit the run's own messages (compaction, labels)
    tail_notes(ctx)                      system notes appended after the messages for this step only (the plan)
    await wrap_model(call, call_next)    around every model call made through Agent._think: steps, result reviews,
                                         acceptance checks (planning.make and experience.reflect call the brain
                                         directly)
    await after_step(ctx, messages, reply) after the model's reply for a step: may replace it (loop stop)
    after_tool(ctx, tool, name, args, result) each tool result before the model sees it: may rewrite it
    await after_tools(ctx, messages)     after a step's tool calls ran (re-planning)
    end_request(ctx, kind, outcome, request) a request is over: outcome is ok | asked | error

Order matters and is fixed in wisp/middleware/__init__.py (`build`). For wrap_model the first middleware is the
outermost. Middlewares that guard safety (tool output labelling) are `critical`: an exception there fails the
step. The others are features: an exception is logged and the run goes on without them, like a failing hook.
`wrap_model` is the exception: whatever is raised there propagates, since a model call's own errors must.

Hooks (wisp/hooks.py) stay what they were: events other parts of Wise listen to (habits, goals). Middlewares are the
run's pipeline; a middleware may also subscribe to hook events in `setup`.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from ..brain import BrainReply


@dataclass
class ModelCall:
    """One request to a model, as it passes through `wrap_model`."""
    messages: list[dict]
    tools: list[dict]
    brain: Any
    ctx: Any = None  # RunContext, or None for calls outside a run
    role: str = "single"  # single | planner | executor
    reason: str = ""
    escalated: bool = False
    meta: dict = field(default_factory=dict)  # middlewares pass notes to each other here


class Middleware:
    name = "middleware"
    critical = False  # True: an exception fails the step instead of being logged and skipped

    def setup(self, agent) -> None:
        self.agent = agent

    async def on_request(self, ctx, request: str) -> str | None:
        return None

    def before_step(self, ctx, messages: list[dict]) -> None:
        return None

    def tail_notes(self, ctx) -> list[str]:
        return []

    async def wrap_model(self, call: ModelCall, call_next: Callable[[ModelCall], Awaitable[BrainReply]]) -> BrainReply:
        return await call_next(call)

    async def after_step(self, ctx, messages: list[dict], reply: BrainReply) -> BrainReply:
        return reply

    def after_tool(self, ctx, tool, name: str, args: dict, result: str) -> str:
        return result

    async def after_tools(self, ctx, messages: list[dict]) -> None:
        return None

    def end_request(self, ctx, kind: str, outcome: str, request: str) -> None:
        return None


class Pipeline:
    """The ordered middlewares of an agent, and the calls the run loops make into them."""

    def __init__(self, middlewares: list[Middleware], log: Callable[[str], Any] | None = None):
        self.middlewares = list(middlewares)
        self.log = log or (lambda text: None)
        self.errors: list[tuple[str, str]] = []

    def setup(self, agent) -> None:
        for m in self.middlewares:
            m.setup(agent)

    def names(self) -> list[str]:
        return [m.name for m in self.middlewares]

    def get(self, name: str) -> Middleware | None:
        return next((m for m in self.middlewares if m.name == name), None)

    def _failed(self, m: Middleware, stage: str, e: Exception) -> None:
        from ..workflows import WorkflowStopped
        from .model_retry import ModelUnavailable
        if m.critical or isinstance(e, (WorkflowStopped, ModelUnavailable)):
            raise e  # also: the run was stopped, or the model is down; a feature stage can't paper over that
        self.errors = (self.errors + [(m.name, f"{stage}: {type(e).__name__}: {e}")])[-20:]
        self.log(f"Middleware {m.name} failed in {stage}: {type(e).__name__}: {e}")

    def _overrides(self, m: Middleware, stage: str) -> bool:
        return getattr(type(m), stage) is not getattr(Middleware, stage)

    async def on_request(self, ctx, request: str) -> str:
        notes = []
        for m in self.middlewares:
            if not self._overrides(m, "on_request"):
                continue
            try:
                note = await m.on_request(ctx, request)
            except Exception as e:
                self._failed(m, "on_request", e)
                continue
            if isinstance(note, str) and note.strip():
                notes.append(note.strip())
        return "\n\n".join(notes)

    def before_step(self, ctx, messages: list[dict]) -> None:
        for m in self.middlewares:
            if self._overrides(m, "before_step"):
                try:
                    m.before_step(ctx, messages)
                except Exception as e:
                    self._failed(m, "before_step", e)

    def tail_notes(self, ctx) -> list[dict]:
        out = []
        for m in self.middlewares:
            if not self._overrides(m, "tail_notes"):
                continue
            try:
                out += [{"role": "system", "content": n} for n in m.tail_notes(ctx) or [] if n]
            except Exception as e:
                self._failed(m, "tail_notes", e)
        return out

    async def call_model(self, call: ModelCall, innermost: Callable[[ModelCall], Awaitable[BrainReply]]) -> BrainReply:
        chain = innermost
        for m in reversed(self.middlewares):
            if self._overrides(m, "wrap_model"):
                chain = _bind(m, chain)
        return await chain(call)

    async def after_step(self, ctx, messages: list[dict], reply: BrainReply) -> BrainReply:
        for m in self.middlewares:
            if self._overrides(m, "after_step"):
                try:
                    reply = await m.after_step(ctx, messages, reply)
                except Exception as e:
                    self._failed(m, "after_step", e)
        return reply

    def after_tool(self, ctx, tool, name: str, args: dict, result: str) -> str:
        for m in self.middlewares:
            if self._overrides(m, "after_tool"):
                try:
                    result = m.after_tool(ctx, tool, name, args, result)
                except Exception as e:
                    self._failed(m, "after_tool", e)
        return result

    async def after_tools(self, ctx, messages: list[dict]) -> None:
        for m in self.middlewares:
            if self._overrides(m, "after_tools"):
                try:
                    await m.after_tools(ctx, messages)
                except Exception as e:
                    self._failed(m, "after_tools", e)

    def end_request(self, ctx, kind: str, outcome: str, request: str) -> None:
        for m in self.middlewares:
            if self._overrides(m, "end_request"):
                try:
                    m.end_request(ctx, kind, outcome, request)
                except Exception as e:
                    self._failed(m, "end_request", e)


def _bind(m: Middleware, call_next):
    async def run(call: ModelCall) -> BrainReply:
        return await m.wrap_model(call, call_next)
    return run
