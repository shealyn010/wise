"""wisp/lc/convert.py: Wise dicts survive the trip through LangGraph's state byte for byte (json.dumps, key order
included), tool-call ids are unique inside the state whatever the provider sent, and a step's BrainReply comes back
as the same object."""
import json
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage, ToolMessage
from langgraph.graph.message import REMOVE_ALL_MESSAGES

from wisp.agent import tool_call_message
from wisp.brain import BrainReply, ToolCall
from wisp.lc.convert import IdMap, reply_of, reply_to_ai, to_dicts, to_lc
from wisp.lc.middleware import _write_back

# These tests pick their loop themselves (Config(langgraph_loop=...)) or run none: once, whatever --loop says.
pytestmark = pytest.mark.parametrize("wise_loop", ["langgraph"], indirect=True)

GOLDENS = Path(__file__).parent.parent / "parity" / "goldens"


def golden_lists() -> list[tuple[str, list[dict]]]:
    """Every message list a brain received in the parity goldens."""
    out = []
    for path in sorted(GOLDENS.glob("*.json")):
        events = json.loads(path.read_text(encoding="utf-8"))["events"]
        out += [(f"{path.stem}#{i}", e["messages"]) for i, e in enumerate(events) if e["ev"] == "brain"]
    return out


def assistant(content, *calls, reasoning=None):
    """An assistant dict as tool_call_message writes it: calls are (id, name, arguments string)."""
    msg = {"role": "assistant", "content": content, "tool_calls": [
        {"id": i, "type": "function", "function": {"name": n, "arguments": a}} for i, n, a in calls]}
    if reasoning is not None:
        msg["reasoning_content"] = reasoning
    return msg


def tool(i, name, content):
    return {"role": "tool", "tool_call_id": i, "name": name, "content": content}


SYSTEM = [{"role": "system", "content": "You are Wise."}, {"role": "system", "content": "Now: Monday"},
          {"role": "user", "content": "go"}]
EXTRA = {
    "reasoning": SYSTEM + [assistant("Let me look.", ("call_a", "todo_list", "{}"), reasoning="first the list"),
                           tool("call_a", "todo_list", "[]")],
    "raw_arguments": SYSTEM + [assistant("", ("call_a", "goal_list", json.dumps({"_raw": "{oops"}))),
                               tool("call_a", "goal_list", "ERROR: bad arguments")],
    "empty_ids": SYSTEM + [assistant("", ("", "todo_list", "{}"), ("", "goal_list", "{}")),
                           tool("", "todo_list", "one"), tool("", "goal_list", "two")],
    "ids_repeat_across_steps": SYSTEM + [assistant("", ("call_0", "todo_list", "{}")),
                                         tool("call_0", "todo_list", "a"),
                                         assistant("", ("call_0", "goal_list", "{}")),
                                         tool("call_0", "goal_list", "b")],
    "unicode": SYSTEM + [assistant("看一下", ("call_u", "memory_write",
                                              json.dumps({"content": "喜欢绿茶 🍵"}, ensure_ascii=False))),
                         tool("call_u", "memory_write", "已保存 ✓")],
    "mid_history_system": SYSTEM + [{"role": "system", "content": "a lesson"},
                                    assistant("", ("call_a", "todo_list", "{}")), tool("call_a", "todo_list", "[]"),
                                    {"role": "system", "content": "[LOOP DETECTED] stop"}],
    "non_dict_arguments": SYSTEM + [assistant("", ("call_a", "todo_list", '["x"]')),
                                    tool("call_a", "todo_list", "ERROR: arguments must be an object")],
    "floats_and_nesting": SYSTEM + [assistant("", ("call_f", "t", json.dumps({"x": 1.5e16, "y": [1, {"z": None}]})))],
    "extra_keys": SYSTEM + [{"role": "user", "content": "hi", "name": "dana"}],
    "tool_without_name": SYSTEM + [assistant("", ("call_a", "t", "{}")),
                                   {"role": "tool", "tool_call_id": "call_a", "content": "ok"}],
}
CASES = golden_lists() + list(EXTRA.items())


def dumps(x):
    return json.dumps(x, ensure_ascii=False)


@pytest.mark.parametrize("name, dicts", CASES, ids=[c[0] for c in CASES])
def test_round_trip_is_byte_identical(name, dicts):
    idmap = IdMap()
    msgs = to_lc(dicts, idmap)
    back = to_dicts(msgs, idmap)
    assert back == dicts and dumps(back) == dumps(dicts)
    back[-1]["content"] = "edited"  # callers get copies: editing one leaves the state alone
    assert to_dicts(msgs, idmap) == dicts


def _object_arguments(dicts) -> bool:
    return all(isinstance(json.loads(tc["function"]["arguments"]), dict)
               for m in dicts for tc in m.get("tool_calls") or [])


PLAIN = [c for c in golden_lists() if _object_arguments(c[1])]


def test_only_the_non_object_arguments_history_is_left_out_of_the_plain_cases():
    """Arguments that aren't a JSON object are kept by the dict only (test_round_trip_is_byte_identical has them)."""
    left_out = {c[0] for c in golden_lists()} - {c[0] for c in PLAIN}
    assert left_out and all(n.startswith("non_dict_arguments") for n in left_out)


@pytest.mark.parametrize("name, dicts", PLAIN, ids=[c[0] for c in PLAIN])
def test_plain_conversion_is_exact_for_what_wise_writes(name, dicts):
    """Without the dicts riding along, the table alone reproduces every other history the goldens hold."""
    idmap = IdMap()
    msgs = to_lc(dicts, idmap)
    for m in msgs:
        m.response_metadata.pop("wise_dict")
    assert dumps(to_dicts(msgs, idmap)) == dumps(dicts)


@pytest.mark.parametrize("name", ["empty_ids", "ids_repeat_across_steps"])
def test_ids_in_the_state_are_unique_and_pair_results_with_their_calls(name):
    idmap = IdMap()
    msgs = to_lc(EXTRA[name], idmap)
    call_ids = [c["id"] for m in msgs if isinstance(m, AIMessage) for c in m.tool_calls]
    assert len(set(call_ids)) == len(call_ids) and all(call_ids)
    results = [m.tool_call_id for m in msgs if isinstance(m, ToolMessage)]
    assert results == call_ids  # each result answers its own call, in order


def test_an_id_used_once_is_kept():
    idmap = IdMap()
    assert idmap.to_lc("call_abc") == "call_abc"
    again = idmap.to_lc("call_abc")
    assert again != "call_abc" and idmap.to_wise(again) == "call_abc"
    blank = idmap.to_lc("")
    assert blank.startswith("wise-") and idmap.to_wise(blank) == ""
    assert idmap.to_wise("unknown") == "unknown"


def test_a_message_edited_in_the_state_is_converted_not_taken_from_its_dict():
    idmap = IdMap()
    msgs = to_lc(EXTRA["reasoning"], idmap)
    msgs[-1] = msgs[-1].model_copy(update={"content": "[cleared]"})
    assert to_dicts(msgs, idmap)[-1] == tool("call_a", "todo_list", "[cleared]")


def reply(**kw):
    return BrainReply(**{"content": "Checking.", "tool_calls": [ToolCall("todo_list", {"q": "milk"}, "call_1"),
                                                                ToolCall("goal_list", {}, "")],
                         "reasoning": "think", "usage": {"prompt_tokens": 120, "completion_tokens": 7},
                         "cached_tokens": 100, "finish_reason": "tool_calls", **kw})


def test_reply_comes_back_as_the_same_object():
    r = reply()
    ai = reply_to_ai(r, IdMap())
    assert reply_of(ai) is r
    assert ai.usage_metadata["input_tokens"] == 120 and ai.usage_metadata["output_tokens"] == 7
    assert ai.additional_kwargs == {"reasoning_content": "think"}
    assert ai.response_metadata["finish_reason"] == "tool_calls"


def test_a_graph_reply_replays_as_tool_call_message():
    idmap = IdMap()
    r = reply()
    assert to_dicts([reply_to_ai(r, idmap)], idmap) == [tool_call_message(r)]
    ai = reply_to_ai(r, idmap)  # the same reply again: new, still unique ids inside the state
    assert len({c["id"] for c in ai.tool_calls} | {c["id"] for c in reply_to_ai(r, idmap).tool_calls}) == 4


def test_non_dict_arguments_are_shown_but_the_original_is_kept():
    r = BrainReply(tool_calls=[ToolCall("todo_list", ["x"], "call_1")])
    ai = reply_to_ai(r, IdMap())
    assert ai.tool_calls[0]["args"] == {"_non_dict": "['x']"}
    assert reply_of(ai).tool_calls[0].arguments == ["x"]
    assert to_dicts([ai], IdMap())[0]["tool_calls"][0]["function"]["arguments"] == '["x"]'


def test_write_back_replaces_in_place_and_keeps_ids():
    idmap = IdMap()
    msgs = to_lc(EXTRA["empty_ids"], idmap)
    for i, m in enumerate(msgs):
        m.id = f"m{i}"
    before = to_dicts(msgs, idmap)
    after = [dict(m) for m in before]
    after[4] = {**after[4], "content": "[cleared]"}  # the first of two results whose calls both had id ""
    out = _write_back(msgs, before, after, idmap)
    assert len(out) == 1 and out[0].id == "m4" and out[0].tool_call_id == msgs[4].tool_call_id
    assert to_dicts([*msgs[:4], out[0], msgs[5]], idmap) == after
    grown = _write_back(msgs, before, after + [{"role": "system", "content": "note"}], idmap)
    assert grown[0].id == REMOVE_ALL_MESSAGES and len(grown) == len(after) + 2
