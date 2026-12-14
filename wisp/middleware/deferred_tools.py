"""Deferred tools: rarely used tools are named in the system prompt but their schemas aren't sent with every call
(after deer-flow's deferred_tool_filter_middleware and tool_search). With ~90 tools the schemas were ~34k characters
on every model call; most requests use a handful.

The model gets the names in one prompt line and loads what it needs with tool_search ("select:a,b" or keywords).
A loaded tool stays available for the rest of the request. Calling a deferred tool directly still works: Sentinel and
the tool's own checks apply as always, and the tool's schema is sent from the next step on (so a call with wrong
arguments can be fixed). Hiding a schema is about tokens, never about safety. Off with WISP_DEFER_TOOLS=0."""
from __future__ import annotations

import json
import re

from .base import Middleware, ModelCall

DEFERRED = {
    "market_quote", "market_news", "market_kline", "market_sentiment", "market_explain", "tech_news",
    "server_list", "server_check", "server_history", "server_restart",
    "shop_search", "shop_buy", "artifact_create", "artifact_update",
    "workflow_create", "workflow_status", "workflow_wait", "workflow_result", "workflow_cancel",
    "screen_look", "computer_look", "computer_browse", "computer_act",
    "avatar_get", "avatar_create", "avatar_edit", "avatar_set",
    "mcp_tools", "mcp_call", "space_create", "idea_add", "secret_list",
    "mail_mute", "mail_unmute", "mail_mute_list", "proactive_prefs", "goal_autopilot", "goal_subscribe",
}
MAX_RESULTS = 5


def search(tools: dict, query: str, deferred=DEFERRED) -> list:
    """Tools matching the query: "select:a,b" by exact name, otherwise keywords against names and descriptions."""
    query = (query or "").strip()[:256]
    if query.lower().startswith("select:"):
        names = [n.strip() for n in query[7:].split(",") if n.strip()]
        return [tools[n] for n in names if n in tools and n in deferred]
    terms = list(dict.fromkeys(t for t in re.split(r"[\s,;/]+", query.lower()) if t))[:16]
    if not terms:
        return []
    scored = []
    for order, name in enumerate(sorted(deferred)):
        tool = tools.get(name)
        if tool is None:
            continue
        text = f"{name} {tool.description}".lower()
        hits = sum(1 for t in terms if t in text)
        if hits:
            scored.append((-hits, -sum(1 for t in terms if t in name), order, tool))
    return [t for *_, t in sorted(scored, key=lambda x: x[:3])[:MAX_RESULTS]]


async def h_tool_search(ctx, a: dict) -> str:
    from ..tools import TOOLS
    found = search(TOOLS, str(a.get("query", "")))
    if not found:
        return f"No tools found matching: {a.get('query', '')}. Use select:<name> with a name from the list."
    ctx.promoted.update(t.name for t in found)
    return ("Loaded; you can call these now:\n"
            + json.dumps([t.schema()["function"] for t in found], ensure_ascii=False, separators=(",", ":")))


class DeferredTools(Middleware):
    name = "deferred_tools"

    def setup(self, agent):
        super().setup(agent)
        agent.hooks.on("prompt", lambda background, thread_id: self.prompt_line(), name="tools.deferred")

    @property
    def on(self) -> bool:
        return bool(getattr(self.agent.cfg, "defer_tools", False))

    def hidden(self) -> list[str]:
        return sorted(n for n in DEFERRED if n in self.agent.tools)

    def prompt_line(self) -> str:
        if not self.on or not (names := self.hidden()):
            return ""
        return ("## More tools\nThese tools exist but aren't loaded yet: " + ", ".join(names)
                + ". To use one, first call tool_search with \"select:<name>[,<name>]\" (or keywords) to load it.")

    async def wrap_model(self, call: ModelCall, call_next):
        if call.tools:
            if not self.on:
                call.tools = [t for t in call.tools if t["function"]["name"] != "tool_search"]
            else:
                shown = getattr(call.ctx, "promoted", set()) if call.ctx is not None else set()
                call.tools = [t for t in call.tools if t["function"]["name"] not in DEFERRED
                              or t["function"]["name"] in shown]
        return await call_next(call)

    def after_tool(self, ctx, tool, name, args, result):
        if self.on and name in DEFERRED:
            ctx.promoted.add(name)  # called without loading it first: its schema goes along from the next step
        return result
