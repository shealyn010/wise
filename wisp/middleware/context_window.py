"""The model's context window: a request that would not fit is trimmed before it is sent, and a provider's "context
length exceeded" error is retried once with a smaller copy (after deer-flow's context budget and overflow retry,
with the lessons of bytedance/deer-flow PR #9232).

ContextBudget clears old tool results by character count; this stage knows the window itself (Brain.context_window,
0 = unknown) and counts everything the provider counts. Lessons applied:
  - The system prompt and the bound tool schemas count against the window and can't be trimmed: they are fixed
    overhead, taken out of the budget before any history is. Each schema is counted on its own; one that can't be
    serialized is skipped, never the whole catalog, and an estimate never fails a model call.
  - Count the tools the provider actually receives: this stage sits inside DeferredTools, so call.tools no longer
    holds the hidden schemas (in deer-flow the retry wrapped the filter and counted them).
  - When counting tools leaves no room for the current turn, the retry is sized as if there were no tools, so
    counting them never cancels a retry that would otherwise be sent. No stated limit: aim at 60% of the messages.
  - Fixed overhead alone over the budget: the request goes through unchanged, with one warning per (fixed, budget),
    not one per call; the tool count is cached per tool list (keyed on every schema's full content, so a tool
    whose parameters change is counted again).
  - An unchanged (or bigger) request is never sent again: if even the current turn alone is too big, the original
    error stands.

Only an outgoing copy is trimmed: the run's own messages (and ctx.cleared, the result reviewer's evidence) stay as
they are. Units, oldest first: tool results are replaced by a short note, then whole older units are dropped. An
assistant message with tool calls and the tool results answering it are one unit (OpenAI format needs every call
followed by its result); system messages and the current turn (from the oldest request still being answered on)
are never touched. A retry is always smaller than the request that failed, and a learned window is kept in the
estimate's units (scaled by what the provider said it counted), since that is what the guard compares it with.
Tokens are estimated, not counted: a quarter token per ASCII character, one per other character (Wise talks Chinese,
and CJK is about one token per character, so len/4 would undercount it four times)."""
from __future__ import annotations

import json
import math
import re
from dataclasses import replace

import httpx

from .base import Middleware, ModelCall

FRAME = 4  # per-message framing tokens (role, separators)
IMAGE = 1000  # a non-text content part (an image): its data URL is not what the model is charged for
NO_LIMIT_SHARE = 0.6  # the error states no limit: aim the retry at this share of what was sent
NOTE = "[Earlier tool result removed to fit the model's context window ({n} characters).]"
OVERFLOW_WORDS = ("context length", "context_length_exceeded", "maximum context", "context size", "exceed_context_size",
                  "prompt is too long", "too many tokens", "上下文")
LIMIT_RES = [re.compile(p, re.I) for p in (r"maximum context length is\s*(\d+)", r'"n_ctx"\s*:\s*(\d+)',
                                            r"context size\s*\(?\s*(\d+)")]
# The prompt tokens the provider counted, and whether that count includes the tool schemas: OpenAI's "resulted in N
# tokens (X in the messages, Y in the functions)" totals both, its bare "(X in the messages" leaves the tools out.
PROMPT_RES = [(re.compile(p, re.I), with_tools) for p, with_tools in (
    (r'"n_prompt_tokens"\s*:\s*(\d+)', True), (r"resulted in\s*(\d+)\s*tokens", True),
    (r"\((\d+) in the messages", False))]


def estimate(text: str) -> int:
    """Tokens in text: ceil(ASCII characters / 4) plus one per non-ASCII character."""
    if not text:
        return 0
    ascii_chars = len(text.encode("ascii", "ignore"))
    return math.ceil(ascii_chars / 4) + (len(text) - ascii_chars)


def message_tokens(m: dict) -> int:
    content = m.get("content")
    if isinstance(content, list):
        n = sum(estimate(p.get("text") or "") if isinstance(p, dict) and p.get("type") == "text" else IMAGE
                for p in content)
    else:
        n = estimate(content if isinstance(content, str) else "")
    n += estimate(m.get("reasoning_content") or "")  # DeepSeek's replayed reasoning is sent and counted
    for tc in m.get("tool_calls") or []:
        fn = (tc or {}).get("function") or {}
        args = fn.get("arguments") or ""
        n += estimate(str(fn.get("name") or "")) + estimate(args if isinstance(args, str) else _dumps(args))
    return n + FRAME


def tool_tokens(tools: list[dict]) -> int:
    """The bound tool schemas, each on its own; one that can't be serialized is skipped."""
    n = 0
    for t in tools or []:
        try:
            n += estimate(json.dumps(t, ensure_ascii=False))
        except (TypeError, ValueError):
            continue
    return n


def reserve(window: int) -> int:
    """Room left for the reply."""
    return max(2048, window // 8)


def _dumps(value) -> str:
    try:
        return json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        return ""


def _lead(messages: list[dict]) -> int:
    i = 0
    while i < len(messages) and messages[i].get("role") == "system":
        i += 1
    return i


def current(messages: list[dict]) -> int:
    """Where the protected current turn starts: the first user message after the last finished reply. A message that
    arrives while an earlier one is still being worked on joins the same run (the chat loop folds it in), so the
    earlier request and the work done for it are still current; the last user message alone would drop them."""
    users = [i for i, m in enumerate(messages) if m.get("role") == "user"]
    if not users:
        return _lead(messages)
    done = max((i for i, m in enumerate(messages[:users[-1]])
                if m.get("role") == "assistant" and not m.get("tool_calls")), default=-1)
    return min(i for i in users if i > done)


def units(messages: list[dict]) -> list[list[int]]:
    """Indexes of the trimmable units, oldest first: everything between the leading system messages and the
    current turn, except system messages. An assistant message with tool calls and its tool results are one unit."""
    lead = _lead(messages)
    cur = max(current(messages), lead)
    out, i = [], lead
    while i < cur:
        m = messages[i]
        i += 1
        if m.get("role") == "system":
            continue
        unit = [i - 1]
        if m.get("role") == "assistant" and m.get("tool_calls"):
            while i < cur and messages[i].get("role") == "tool":
                unit.append(i)
                i += 1
        out.append(unit)
    return out


def floor(messages: list[dict]) -> int:
    """What is left once every trimmable unit is dropped: system messages and the current turn."""
    gone = {j for u in units(messages) for j in u}
    return sum(message_tokens(m) for i, m in enumerate(messages) if i not in gone)


def trim(messages: list[dict], limit: int) -> tuple[list[dict], int, int, int]:
    """A copy of messages that fits `limit` tokens if it can: older tool results become a note, then older units
    are dropped. Returns (copy, results trimmed, messages dropped, tokens left). `messages` is not changed."""
    out = list(messages)
    cost = [message_tokens(m) for m in messages]
    total = sum(cost)
    trimmed, gone, parts = 0, set(), units(messages)
    for unit in parts:
        for j in unit:
            if total <= limit:
                break
            m = out[j]
            if m.get("role") != "tool":
                continue
            content = m.get("content")
            size = len(content) if isinstance(content, str) else len(_dumps(content))
            short = {**m, "content": NOTE.format(n=size)}
            new = message_tokens(short)
            if new >= cost[j]:
                continue
            out[j], total, cost[j] = short, total - cost[j] + new, new
            trimmed += 1
    for unit in parts:
        if total <= limit:
            break
        gone.update(unit)
        total -= sum(cost[j] for j in unit)
    return [m for i, m in enumerate(out) if i not in gone], trimmed, len(gone), total


def overflowed(e: BaseException) -> str | None:
    """The error's body if it is a provider's "the prompt is too long", else None."""
    if not isinstance(e, httpx.HTTPStatusError) or e.response.status_code not in (400, 413):
        return None
    try:
        body = e.response.text
    except Exception:
        return None
    return body if any(w in body.lower() for w in OVERFLOW_WORDS) else None


def stated(body: str) -> tuple[int, int, bool]:
    """(window limit, prompt tokens the provider counted, whether that count includes the tool schemas) from an
    overflow error; 0 where it doesn't say."""
    limit = next((int(m.group(1)) for p in LIMIT_RES if (m := p.search(body)) and int(m.group(1)) > 0), 0)
    for p, with_tools in PROMPT_RES:
        if (m := p.search(body)) and int(m.group(1)) > 0:
            return limit, int(m.group(1)), with_tools
    return limit, 0, True


class ContextWindow(Middleware):
    name = "context_window"

    def __init__(self):
        self._tool_counts: dict[tuple, int] = {}
        self._said: set[tuple] = set()

    def tools_cost(self, tools: list[dict]) -> int:
        """tool_tokens, cached per tool list: same schemas (all of each one, not only its name) -> same count."""
        key = tuple(_tool_key(t) for t in tools or [])
        if key not in self._tool_counts:
            if len(self._tool_counts) > 64:
                self._tool_counts.clear()
            self._tool_counts[key] = tool_tokens(tools)
        return self._tool_counts[key]

    def _log(self, call: ModelCall, text: str, once: tuple | None = None) -> None:
        if once is not None:
            if once in self._said:
                return
            self._said.add(once)
        self.agent.db.log("context", text, getattr(call.ctx, "run_id", None))

    async def wrap_model(self, call: ModelCall, call_next):
        try:
            tools = self.tools_cost(call.tools)
            sent = self.guard(call, tools)
        except Exception as e:  # an estimate never fails a model call
            self._log(call, f"Context window check failed ({type(e).__name__}: {e}); sending the request as it is")
            tools, sent = 0, call
        try:
            return await call_next(sent)
        except httpx.HTTPStatusError as e:
            body = overflowed(e)
            if body is None or (retry := self.smaller(call, sent, body, tools)) is None:
                raise
        return await call_next(retry)

    def guard(self, call: ModelCall, tools: int) -> ModelCall:
        """Trim before sending when the window is known and the request would not fit it."""
        window = int(getattr(call.brain, "context_window", 0) or 0)
        if window <= 0:
            return call
        budget = window - reserve(window)
        msgs = sum(message_tokens(m) for m in call.messages)
        if msgs + tools <= budget:
            return call
        fixed = sum(message_tokens(m) for m in call.messages[:_lead(call.messages)]) + tools
        if fixed > budget:
            self._log(call, f"Warning: the system prompt and tool schemas (~{fixed} tokens) alone exceed the model's "
                            f"context budget ({budget} of {window}); sending the request as it is",
                      once=(fixed, budget))
            return call
        out, trimmed, dropped, left = trim(call.messages, budget - tools)
        if not trimmed and not dropped:
            self._log(call, f"The current turn alone exceeds the model's context budget ({budget} of {window} "
                            "tokens); sending it as it is", once=("turn", budget))
            return call
        call.meta["context_window"] = {"trimmed": trimmed, "dropped": dropped}
        self._log(call, f"Trimmed the prompt to fit the model's context window ({window} tokens): {trimmed} earlier "
                        f"tool result(s) shortened, {dropped} earlier message(s) left out")
        if left + tools > budget:
            self._log(call, f"Still over the context budget after trimming ({budget} of {window} tokens); "
                            "the provider decides", once=("over", budget))
        return replace(call, messages=out)

    def smaller(self, call: ModelCall, sent: ModelCall, body: str, tools: int) -> ModelCall | None:
        """The one retry after a context overflow, or None when nothing smaller can be sent."""
        limit, counted, with_tools = stated(body)
        sent_msgs = sum(message_tokens(m) for m in sent.messages)
        least = floor(call.messages)
        # Into our estimate's units: what we estimated for what the provider counted.
        scale = (sent_msgs + (tools if with_tools else 0)) / counted if counted else 1.0
        target = None
        if limit:
            if not int(getattr(call.brain, "context_window", 0) or 0):
                learned = int(limit * scale)  # the guard compares it with our estimates, so in our units
                try:
                    call.brain.context_window = learned
                    self._log(call, f"Learned the model's context window from its error: {limit} tokens"
                                    + (f" (~{learned} in Wise's estimate)" if learned != limit else ""))
                except AttributeError:
                    pass
            room = (limit - reserve(limit)) * scale
            # Tools take their share first; if that leaves no room for the current turn, size the retry as without
            # tools rather than cancel it (the provider may count schemas differently).
            target = int(room - tools) if room - tools >= least else int(room)
        # The request that failed is the ceiling: the window may already have been trimmed to, and a target at or
        # over it (our units are off, or the without-tools sizing) would send it again or put history back.
        if target is None or target >= sent_msgs:
            target = int(sent_msgs * NO_LIMIT_SHARE)
        if least > target:
            self._log(call, f"The model's context was exceeded and the current turn alone (~{least} tokens) is over "
                            f"the target ({target}); not retrying")
            return None
        out, trimmed, dropped, left = trim(call.messages, target)
        if left >= sent_msgs:  # never send the same request, or a bigger one, again
            return None
        call.meta["context_window"] = {"trimmed": trimmed, "dropped": dropped, "retry": True}
        self._log(call, f"The model's context was exceeded{f' (limit {limit} tokens)' if limit else ''}; retrying "
                        f"once with {trimmed} earlier tool result(s) shortened and {dropped} earlier message(s) "
                        "left out")
        return replace(call, messages=out)


def _tool_key(t) -> str:
    try:
        return json.dumps(t, ensure_ascii=False, sort_keys=True, default=repr)
    except (TypeError, ValueError):
        return f"?{id(t)}"
