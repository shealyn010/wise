"""In-run compaction: within one request tool results pile up in the prompt. Past RUN_TOOL_CHARS characters of them
the oldest are replaced by a short note (the call itself stays, so the model knows what it did) until at most
RUN_TOOL_KEEP remain; the latest step's results are never cleared. One batch well below the trigger keeps the prompt
prefix stable for many steps (prefix cache)."""
from __future__ import annotations

import json

from .base import Middleware

RUN_TOOL_CHARS = 60_000
RUN_TOOL_KEEP = 24_000
# Kept through compaction: a document's number and outline, and a skill's instructions, guide the rest of the run
# (seen live: with the outline cleared, the model reopened the document and searched again, wasting steps).
KEEP_RESULTS = {"doc_open", "skill_load"}


class ContextBudget(Middleware):
    name = "context_budget"

    def before_step(self, ctx, messages):
        compact_tool_results(messages, ctx)


def compact_tool_results(messages: list[dict], ctx) -> int:
    """Clear the oldest tool results of this run once they outgrow RUN_TOOL_CHARS (see the constants).

    Only the prompt copy changes: the original goes to ctx.cleared for the result reviewer, the run's labels
    (tainted, untrusted) stay as they are, and the call's signature leaves loop detection so the model may
    repeat the call to see the exact text again. Returns how many results were cleared."""
    live = [m for m in messages if m.get("role") == "tool" and m.get("tool_call_id") not in ctx.cleared]
    total = sum(len(m.get("content") or "") for m in live)
    if total <= RUN_TOOL_CHARS:
        return 0
    sigs, shown = {}, {}
    for m in messages:
        for tc in m.get("tool_calls") or []:
            try:
                args = json.loads(tc["function"]["arguments"])
            except (KeyError, TypeError, ValueError):
                continue
            sigs[tc.get("id")] = tc["function"]["name"] + json.dumps(args, sort_keys=True, ensure_ascii=False,
                                                                       default=str)
            shown[tc.get("id")] = json.dumps(args, ensure_ascii=False, default=str)[:200]
    # The latest step's results are never cleared, however large: the model hasn't used them yet. (Seen live: eight
    # parallel doc_reads of 64k characters were cleared before the answer, re-read, cleared again, until the step
    # limit.) A step is one assistant message; its parallel calls belong together.
    last = next((m for m in reversed(messages) if m.get("tool_calls")), None)
    newest = {tc.get("id") for tc in (last or {}).get("tool_calls") or []}
    cleared = 0
    for m in live:
        if total <= RUN_TOOL_KEEP:
            break
        if m.get("name") in KEEP_RESULTS or m.get("tool_call_id") in newest:
            continue
        original = m.get("content") or ""
        call = f"{m.get('name', 'tool')} {shown.get(m.get('tool_call_id'), '')}".strip()
        m["content"] = (f"[Earlier result of {call} cleared to save space ({len(original)} characters). "
                        "Rely on what you already took from it; call the tool again only if you need the exact text.]")
        ctx.cleared[m.get("tool_call_id")] = original
        ctx.call_sigs.discard(sigs.get(m.get("tool_call_id")))
        total -= len(original) - len(m["content"])
        cleared += 1
    if cleared:
        ctx.db.log("compact", f"Cleared {cleared} earlier tool result(s) from this run's prompt", ctx.run_id)
    return cleared


def full_evidence(messages: list[dict], ctx) -> list[dict]:
    """The run's messages with cleared tool results restored: what the result reviewer checks against."""
    if not ctx.cleared:
        return messages
    return [{**m, "content": ctx.cleared[m["tool_call_id"]]}
            if m.get("role") == "tool" and m.get("tool_call_id") in ctx.cleared else m for m in messages]
