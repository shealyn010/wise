"""Hook manager: one place where the agent's lifecycle events are declared and where modules plug into them.

Before this, every extension point was its own ad-hoc wiring (an attribute another module overwrote, a direct
call in the middle of `send`). Now the agent only emits events, and features register handlers:

    agent.hooks.on("user_message", habits_signal, name="habits.signal")
    agent.hooks.on("prompt", habits_block, name="habits.prompt")

Events (payload keyword arguments in brackets):
    user_message   (thread_id, msg)               the user wrote something; observers only
    user_reply     (thread_id, text)              intercept: a handler returning True takes the message
                                                  (the agent then doesn't start a run for it)
    prompt         (background, thread_id)        collect: text blocks appended to the system prompt
    tool_result    (ctx, name, args, result)      observers: after each tool call
    review         (ctx, accepted, feedback)      observers: the result review's verdict on a draft answer
    run_end        (ctx, kind, outcome, request)  observers (awaited): a chat or background run finished

Rules:
- A failing handler is logged and skipped; it never breaks the run or the other handlers.
- Handlers run in priority order (lower first), then registration order.
- Registering the same name again replaces the old handler, so re-wiring (tests, reloads) can't double up.

Hooks are for listening. The run's own stages (retries, compaction, tool output, loop detection, plans, lessons)
are middlewares in wisp/middleware, which run in a fixed order and may change what passes through them.
"""
from __future__ import annotations

import inspect
from dataclasses import dataclass, field
from typing import Any, Callable

EVENTS = ("user_message", "user_reply", "prompt", "tool_result", "review", "run_end")


@dataclass(order=True)
class Hook:
    priority: int
    seq: int
    name: str = field(compare=False)
    fn: Callable[..., Any] = field(compare=False)


class HookManager:
    def __init__(self, log: Callable[[str], Any] | None = None):
        self._hooks: dict[str, list[Hook]] = {e: [] for e in EVENTS}
        self._seq = 0
        self._log = log
        self.errors: list[tuple[str, str]] = []  # (hook name, error), newest last; kept short

    # -- registration ----------------------------------------------------------------------
    def on(self, event: str, fn: Callable[..., Any], name: str | None = None, priority: int = 100) -> str:
        if event not in self._hooks:
            raise ValueError(f"unknown hook event {event!r}; known: {', '.join(EVENTS)}")
        name = name or f"{event}:{getattr(fn, '__qualname__', fn)}"
        self.off(name)
        self._seq += 1
        self._hooks[event].append(Hook(priority, self._seq, name, fn))
        self._hooks[event].sort()
        return name

    def off(self, name: str) -> bool:
        found = False
        for event, hooks in self._hooks.items():
            kept = [h for h in hooks if h.name != name]
            found = found or len(kept) != len(hooks)
            self._hooks[event] = kept
        return found

    def names(self, event: str) -> list[str]:
        return [h.name for h in self._hooks[event]]

    # -- dispatch ---------------------------------------------------------------------------
    def _failed(self, hook: Hook, e: Exception) -> None:
        self.errors = (self.errors + [(hook.name, f"{type(e).__name__}: {e}")])[-20:]
        if self._log:
            try:
                self._log(f"Hook {hook.name} failed: {type(e).__name__}: {e}")
            except Exception:
                pass

    def emit(self, event: str, **payload) -> None:
        """Synchronous observers. An async handler is not allowed here (it would never run)."""
        for h in list(self._hooks[event]):
            try:
                r = h.fn(**payload)
                if inspect.isawaitable(r):
                    if hasattr(r, "close"):
                        r.close()  # don't leave an un-awaited coroutine behind
                    raise TypeError("async handler on a synchronous event; use emit_async")
            except Exception as e:
                self._failed(h, e)

    async def emit_async(self, event: str, **payload) -> None:
        """Observers that may be async; awaited one after another."""
        for h in list(self._hooks[event]):
            try:
                r = h.fn(**payload)
                if inspect.isawaitable(r):
                    await r
            except Exception as e:
                self._failed(h, e)

    def first(self, event: str, **payload) -> Any:
        """Interceptors: the first handler that returns something truthy wins; the rest don't run."""
        for h in list(self._hooks[event]):
            try:
                r = h.fn(**payload)
            except Exception as e:
                self._failed(h, e)
                continue
            if r:
                return r
        return None

    def collect(self, event: str, **payload) -> list[str]:
        """Contributors: non-empty text from every handler, in order."""
        out = []
        for h in list(self._hooks[event]):
            try:
                r = h.fn(**payload)
            except Exception as e:
                self._failed(h, e)
                continue
            if r:
                out.append(str(r))
        return out
