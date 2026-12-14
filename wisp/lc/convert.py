"""Wise message dicts <-> LangChain messages, for the graph's state.

Our own converters, not langchain_core's convert_to_messages / convert_to_openai_messages: those drop
`reasoning_content` (DeepSeek needs it replayed within a tool-call turn) and don't keep Wise's key order. The rule
that matters is that what a brain sees is byte-identical to the legacy loop, so the dicts are the record and the
LangChain messages a view of them:
  - an assistant message the graph produced carries its BrainReply (response_metadata["wise_reply"], for the tools
    to run) and tool_call_message(reply) taken when the step ended ("wise_dict"), exactly what the legacy loop
    appends at that point: a tool that edits its arguments in place later doesn't rewrite the history;
  - a message made from a dict carries that dict (response_metadata["wise_dict"]) and gives it back while the
    message still says the same thing;
  - anything else is converted by the table below, which is exact for every form Wise writes.

    system    <-> SystemMessage(content)
    user      <-> HumanMessage(content)
    assistant <-> AIMessage(content, tool_calls, additional_kwargs={"reasoning_content"} when there is one)
    tool      <-> ToolMessage(content, tool_call_id, name)

Tool-call ids: LangGraph pairs a ToolMessage with its call by id, and decides which calls still have to run by id,
so ids in its state must be unique within the run. Providers don't promise that (OpenAIBrain gives "" when the
endpoint sends no id; some local servers start again at call_0 every step). IdMap keeps an id as it is the first
time it is seen and gives "" and any repeat a 'wise-<n>' id; the dicts keep the original ids."""
from __future__ import annotations

import copy
import json

from langchain_core.messages import AIMessage, BaseMessage, ChatMessage, HumanMessage, SystemMessage, ToolMessage

from ..agent import tool_call_message
from ..brain import BrainReply


class IdMap:
    """Wise tool-call id <-> unique LangGraph id, for one run. "" and any id already seen in this run get
    'wise-<n>'."""

    def __init__(self):
        self._wise: dict[str, str] = {}  # LangGraph id -> Wise id
        self._last: dict[str, str] = {}  # Wise id -> the LangGraph id it got most recently
        self._n = 0

    def to_lc(self, wise_id: str) -> str:
        """A new LangGraph id for a tool call (each call gets its own, even when Wise ids repeat)."""
        wise_id = wise_id or ""
        lc = wise_id
        while not lc or lc in self._wise:
            self._n += 1
            lc = f"wise-{self._n}"
        self._wise[lc] = wise_id
        self._last[wise_id] = lc
        return lc

    def to_wise(self, lc_id: str) -> str:
        return self._wise.get(lc_id, lc_id)

    def find(self, wise_id: str) -> str:
        """The LangGraph id a Wise id got last (a tool result whose call isn't in the same list)."""
        wise_id = wise_id or ""
        return self._last.get(wise_id) or self.to_lc(wise_id)


def _args(raw) -> dict:
    """A history call's arguments for AIMessage.tool_calls (display and LangGraph routing only: tools run the
    original ToolCall, and the dict keeps the exact string)."""
    if isinstance(raw, dict):
        return raw
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return {"_raw": raw}
    return value if isinstance(value, dict) else {"_non_dict": repr(value)}


def to_lc(dicts: list[dict], idmap: IdMap) -> list[BaseMessage]:
    """LangChain messages for Wise dicts. A tool result is paired with the latest unanswered call of the same id
    before it in the list (so two calls with id "" each keep their own result)."""
    out: list[BaseMessage] = []
    pending: dict[str, list[str]] = {}
    for d in dicts:
        role, content = d.get("role"), d.get("content")
        record = {"wise_dict": copy.deepcopy(d)}
        if role == "assistant":
            calls = []
            for tc in d.get("tool_calls") or []:
                wid, fn = tc.get("id") or "", tc.get("function") or {}
                lc = idmap.to_lc(wid)
                pending.setdefault(wid, []).append(lc)
                calls.append({"name": fn.get("name") or "", "args": _args(fn.get("arguments")), "id": lc,
                              "type": "tool_call"})
            extra = {"reasoning_content": d["reasoning_content"]} if "reasoning_content" in d else {}
            m = AIMessage(content=content or "", tool_calls=calls, additional_kwargs=extra, response_metadata=record)
        elif role == "tool":
            wid = d.get("tool_call_id") or ""
            lc = pending[wid].pop(0) if pending.get(wid) else idmap.find(wid)
            m = ToolMessage(content=content if content is not None else "", tool_call_id=lc, name=d.get("name"),
                            response_metadata=record)
        elif role == "system":
            m = SystemMessage(content=content or "", response_metadata=record)
        elif role == "user":
            m = HumanMessage(content=content or "", response_metadata=record)
        else:
            m = ChatMessage(role=str(role), content=content or "", response_metadata=record)
        out.append(m)
    return out


def _same(m: BaseMessage, d: dict, idmap: IdMap) -> bool:
    """The message still says what its dict says (nothing edited the message since it was made)."""
    if isinstance(m, AIMessage):
        return (m.content == (d.get("content") or "")
                and [c["name"] for c in m.tool_calls] == [(tc.get("function") or {}).get("name") or ""
                                                          for tc in d.get("tool_calls") or []])
    if isinstance(m, ToolMessage):
        return m.content == d.get("content") and idmap.to_wise(m.tool_call_id) == (d.get("tool_call_id") or "")
    return m.content == (d.get("content") or "")


def to_dicts(msgs: list[BaseMessage], idmap: IdMap) -> list[dict]:
    """Wise dicts for LangChain messages: fresh copies, so callers may edit them (before_step does)."""
    out = []
    for m in msgs:
        meta = m.response_metadata or {}
        if isinstance(m, AIMessage) and isinstance(meta.get("wise_reply"), BrainReply):
            snap = meta.get("wise_dict")
            out.append(copy.deepcopy(snap) if snap is not None else tool_call_message(meta["wise_reply"]))
        elif isinstance(meta.get("wise_dict"), dict) and _same(m, meta["wise_dict"], idmap):
            out.append(copy.deepcopy(meta["wise_dict"]))
        else:
            out.append(_plain(m, idmap))
    return out


def _plain(m: BaseMessage, idmap: IdMap) -> dict:
    if isinstance(m, AIMessage):
        msg = {"role": "assistant", "content": m.content or "", "tool_calls": [
            {"id": idmap.to_wise(c["id"] or ""), "type": "function",
             "function": {"name": c["name"], "arguments": json.dumps(c["args"], ensure_ascii=False)}}
            for c in m.tool_calls]}
        if "reasoning_content" in m.additional_kwargs:
            msg["reasoning_content"] = m.additional_kwargs["reasoning_content"]
        return msg
    if isinstance(m, ToolMessage):
        return {"role": "tool", "tool_call_id": idmap.to_wise(m.tool_call_id), "name": m.name, "content": m.content}
    if isinstance(m, SystemMessage):
        return {"role": "system", "content": m.content}
    if isinstance(m, HumanMessage):
        return {"role": "user", "content": m.content}
    return {"role": getattr(m, "role", m.type), "content": m.content}


def reply_to_ai(reply: BrainReply, idmap: IdMap) -> AIMessage:
    """The AIMessage for a step's reply. It carries the BrainReply itself, whose ToolCalls the tools run (exact names
    and arguments, non-dict ones included), and the assistant turn as of now, which the history replays byte for
    byte (the legacy loop serialises it here too, before any tool runs)."""
    calls = [{"name": c.name, "id": idmap.to_lc(c.id or ""), "type": "tool_call",
              "args": c.arguments if isinstance(c.arguments, dict) else {"_non_dict": repr(c.arguments)}}
             for c in reply.tool_calls]
    extra = {"reasoning_content": reply.reasoning} if reply.reasoning else {}
    return AIMessage(content=reply.content or "", tool_calls=calls, additional_kwargs=extra,
                     usage_metadata=_usage(reply),
                     response_metadata={"finish_reason": reply.finish_reason, "wise_reply": reply,
                                        "wise_dict": tool_call_message(reply)})


def reply_of(ai: AIMessage) -> BrainReply:
    return ai.response_metadata["wise_reply"]


def _usage(reply: BrainReply) -> dict | None:
    try:
        i = int((reply.usage or {}).get("prompt_tokens", 0))
        o = int((reply.usage or {}).get("completion_tokens", 0))
    except (TypeError, ValueError):
        return None
    if not reply.usage:
        return None
    usage = {"input_tokens": i, "output_tokens": o, "total_tokens": i + o}
    if reply.cached_tokens:
        usage["input_token_details"] = {"cache_read": int(reply.cached_tokens)}
    return usage
