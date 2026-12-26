"""The run pipeline (wisp/middleware): order and isolation, model retries, the output limit, loop detection and
deferred tools."""
import dataclasses
import json

import httpx
import pytest

from conftest import ScriptedBrain, Stack, calls
from wisp.brain import BrainReply, OpenAIBrain, ToolCall
from wisp.middleware import Middleware, Pipeline
from wisp.middleware import deferred_tools as D
from wisp.middleware import loop_detection as L
from wisp.middleware import model_retry as R


class ToolsBrain(ScriptedBrain):
    """ScriptedBrain that also records the tool names each call was offered."""

    def __init__(self, replies, reviews=()):
        super().__init__(replies, reviews)
        self.offered: list[list[str]] = []

    async def complete(self, messages, tools):
        self.offered.append([t["function"]["name"] for t in tools])
        return await super().complete(messages, tools)


def status_error(code: int, body: str = "", headers=None) -> httpx.HTTPStatusError:
    req = httpx.Request("POST", "http://model/v1/chat/completions")
    return httpx.HTTPStatusError("boom", request=req, response=httpx.Response(code, text=body, headers=headers or {},
                                                                              request=req))


# -- the pipeline itself ---------------------------------------------------------------------------
def test_the_agent_builds_its_stages_in_a_fixed_order(cfg):
    s = Stack(cfg)
    assert s.agent.pipeline.names() == ["model_trace", "model_retry", "output_limit", "deferred_tools",
                                        "context_window", "private_memory", "memory_recall", "context_budget", "tool_output",
                                        "loop_detection",
                                        "plan_execute", "lessons"]
    assert "experience.correction" in s.agent.hooks.names("user_message")  # the lessons stage listens to a hook


async def test_a_broken_feature_stage_is_logged_but_a_broken_safety_stage_fails_the_step():
    logged = []

    class Broken(Middleware):
        name = "broken"

        def before_step(self, ctx, messages):
            raise ValueError("bad")

    class Guard(Broken):
        name = "guard"
        critical = True
    p = Pipeline([Broken()], log=logged.append)
    p.before_step(None, [])
    assert "broken" in logged[0] and p.errors[0][0] == "broken"
    with pytest.raises(ValueError):
        Pipeline([Guard()]).before_step(None, [])


# -- model retries ---------------------------------------------------------------------------------
def test_which_failures_are_worth_another_try():
    assert R.kind(httpx.ReadTimeout("slow")) == "timeout"
    assert R.kind(httpx.ConnectError("refused")) == "transient"
    assert R.kind(status_error(503)) == R.kind(status_error(429)) == "transient"
    assert R.kind(status_error(429, '{"error": {"code": "insufficient_quota"}}')) is None  # needs the user
    assert R.kind(status_error(402, "Insufficient Balance")) is None
    assert R.kind(status_error(400)) is None and R.kind(status_error(401)) is None
    assert R.kind(ValueError("bug")) is None
    assert R.retry_after(status_error(429, headers={"retry-after": "2"})) == 2.0
    assert R.retry_after(status_error(429, headers={"retry-after": "3600"})) == R.RETRY_AFTER_MAX  # capped


async def test_a_busy_endpoint_is_retried_and_the_run_goes_on(cfg):
    replies = [status_error(503, headers={"retry-after": "2"}), BrainReply("好了")]

    def flaky(messages):
        r = replies.pop(0)
        if isinstance(r, Exception):
            raise r
        return r
    brain = ScriptedBrain([flaky, flaky])
    s = Stack(cfg, brain)
    slept = []

    async def fake_sleep(t):
        slept.append(t)
    s.agent.pipeline.get("model_retry").sleep = fake_sleep
    await s.agent.send(s.main, "你好")
    await s.idle()
    assert s.agent_texts()[-1] == "好了" and slept == [2.0]


async def test_an_endpoint_that_stays_down_ends_the_run_with_a_plain_message(cfg):
    def down(messages):
        raise status_error(502)
    s = Stack(cfg, ScriptedBrain([down] * 5))
    slept = []

    async def fake_sleep(t):
        slept.append(t)
    s.agent.pipeline.get("model_retry").sleep = fake_sleep
    await s.agent.send(s.main, "你好")
    await s.idle()
    notice = s.db.all("SELECT content FROM messages WHERE kind='notice'")[-1]["content"]
    assert len(slept) == R.ATTEMPTS - 1 and all(R.BASE <= t <= R.CAP for t in slept)
    assert "HTTP 502" in notice and "Something went wrong" not in notice


async def test_a_bad_request_is_not_retried(cfg):
    def bad(messages):
        raise status_error(400)
    s = Stack(cfg, ScriptedBrain([bad, BrainReply("never")]))
    s.agent.pipeline.get("model_retry").sleep = lambda t: pytest.fail("must not wait")
    await s.agent.send(s.main, "你好")
    await s.idle()
    assert "Something went wrong" in s.db.all("SELECT content FROM messages WHERE kind='notice'")[-1]["content"]


# -- output limit ----------------------------------------------------------------------------------
async def test_tool_calls_cut_off_at_the_output_limit_never_run(cfg):
    cut = BrainReply(tool_calls=[ToolCall("memory_write", {"text": "半截"})], finish_reason="length")
    brain = ScriptedBrain([cut, calls(("todo_list", {})), BrainReply("清单好了")])
    s = Stack(cfg, brain)
    await s.agent.send(s.main, "列一下待办")
    await s.idle()
    assert s.agent_texts()[-1] == "清单好了"
    assert any("output limit" in m["content"] for m in brain.seen[1] if m["role"] == "system")
    assert not s.db.one("SELECT 1 FROM activity WHERE kind='tool' AND json_extract(detail,'$.tool')='memory_write'")


async def test_when_the_retry_is_cut_too_nothing_runs_and_the_user_is_told(cfg):
    cut = lambda m: BrainReply(tool_calls=[ToolCall("todo_add", {"text": "x"})], finish_reason="length")
    s = Stack(cfg, ScriptedBrain([cut, cut]))
    await s.agent.send(s.main, "加个待办")
    await s.idle()
    assert "output limit" in s.agent_texts()[-1] and not s.db.all("SELECT * FROM todos")


async def test_the_dropped_reply_still_counts_toward_the_run_budget(cfg):
    cut = BrainReply(tool_calls=[ToolCall("todo_add", {"text": "x"})], finish_reason="length",
                     usage={"prompt_tokens": 100, "completion_tokens": 4000})
    s = Stack(cfg, ScriptedBrain([cut, BrainReply("好", usage={"prompt_tokens": 120, "completion_tokens": 10})]))
    final, ctx = await s.agent.background("加个待办")
    assert final == "好" and ctx.tokens == 100 + 4000 + 120 + 10


async def test_a_background_run_whose_replies_keep_getting_cut_fails_instead_of_finishing(cfg):
    cut = lambda m: BrainReply(tool_calls=[ToolCall("todo_add", {"text": "x"})], finish_reason="length")
    s = Stack(cfg, ScriptedBrain([cut, cut]))
    with pytest.raises(RuntimeError, match="output limit"):
        await s.agent.background("加个待办")
    assert not s.db.all("SELECT * FROM todos")


async def test_the_openai_brain_reports_why_the_model_stopped():
    def handler(request):
        return httpx.Response(200, json={"choices": [{"finish_reason": "length", "message": {"content": "半"}}]})
    brain = OpenAIBrain("http://model/v1", "m", transport=httpx.MockTransport(handler))
    assert (await brain.complete([{"role": "user", "content": "x"}], [])).finish_reason == "length"


# -- loop detection --------------------------------------------------------------------------------
async def test_the_same_call_with_the_same_result_is_warned_then_stopped(cfg):
    brain = ScriptedBrain([calls(("todo_list", {})) for _ in range(6)] + [BrainReply("只能先这样了")])
    s = Stack(cfg, brain)
    await s.agent.send(s.main, "一直看待办")
    await s.idle()
    systems = [[m["content"] for m in seen if m["role"] == "system"] for seen in brain.seen]
    warned = next(i for i, sys in enumerate(systems) if any(x.startswith("[LOOP DETECTED]") for x in sys))
    assert warned == L.WARN  # the step after the third identical result
    assert any(x.startswith("[FORCED STOP]") for x in systems[-1]) and s.agent_texts()[-1] == "只能先这样了"
    assert s.db.one("SELECT COUNT(*) n FROM activity WHERE kind='tool'")["n"] == L.HARD


def test_a_call_whose_result_changes_is_not_a_loop(cfg):
    s = Stack(cfg)
    m = s.agent.pipeline.get("loop_detection")
    from wisp.tools import RunContext
    ctx = RunContext(s.db, s.bus, s.sentinel, cfg.workspace, "r", None)
    for i in range(L.HARD + 2):
        m.after_tool(ctx, None, "workflow_status", {"id": 1}, f"running {i}")
    assert not ctx.loop_stop and not ctx.loop_note


# -- deferred tools --------------------------------------------------------------------------------
def test_tool_search_finds_by_exact_name_and_by_keywords():
    from wisp.tools import TOOLS
    assert [t.name for t in D.search(TOOLS, "select:server_check, nope ,market_quote")] == ["server_check",
                                                                                           "market_quote"]
    assert D.search(TOOLS, "select:goal_complete,mail_send") == []  # only deferred tools load this way
    found = [t.name for t in D.search(TOOLS, "market quote price")]
    assert found[0] == "market_quote" and len(found) <= D.MAX_RESULTS
    assert D.search(TOOLS, "") == [] and D.search(TOOLS, "zzzz") == []


async def test_deferred_tools_stay_out_of_the_prompt_until_loaded(cfg):
    brain = ToolsBrain([calls(("tool_search", {"query": "select:server_list"})), calls(("server_list", {})),
                        BrainReply("没有服务器")])
    s = Stack(dataclasses.replace(cfg, defer_tools=True), brain)
    await s.agent.send(s.main, "看看我的服务器")
    await s.idle()
    first, second = brain.offered[0], brain.offered[1]
    assert "tool_search" in first and "server_list" not in first and "market_quote" not in first
    assert "server_list" in second and "market_quote" not in second
    assert "server_list" in brain.seen[0][0]["content"] and "tool_search" in brain.seen[0][0]["content"]
    before = sum(len(json.dumps(t.schema())) for t in s.agent.tools.values())
    shown = sum(len(json.dumps(s.agent.tools[n].schema())) for n in first)
    assert shown < before * 0.75  # the point: a much shorter tool list on every call


async def test_a_deferred_tool_called_directly_still_runs_and_loads(cfg):
    brain = ToolsBrain([calls(("server_list", {})), BrainReply("好")])
    s = Stack(dataclasses.replace(cfg, defer_tools=True), brain)
    await s.agent.send(s.main, "服务器")
    await s.idle()
    assert "server_list" not in brain.offered[0] and "server_list" in brain.offered[1]
    assert s.db.one("SELECT 1 FROM activity WHERE kind='tool' AND json_extract(detail,'$.tool')='server_list'")


async def test_with_deferral_off_nothing_is_hidden_and_tool_search_is_not_offered(cfg):
    brain = ToolsBrain([BrainReply("好")])
    s = Stack(cfg, brain)
    await s.agent.send(s.main, "你好")
    await s.idle()
    assert "server_list" in brain.offered[0] and "tool_search" not in brain.offered[0]
    assert "More tools" not in brain.seen[0][0]["content"]


async def test_a_follow_up_keeps_the_loaded_tools_but_a_new_request_starts_over(cfg):
    from wisp.tools import RunContext
    s = Stack(cfg)
    ctx = RunContext(s.db, s.bus, s.sentinel, cfg.workspace, "r", s.main)
    ctx.promoted.add("server_list"); ctx.loop["x"] = ("d", 4); ctx.plan_tried = True
    ctx.new_request()
    assert ctx.promoted == set() and ctx.loop == {} and not ctx.plan_tried


# -- context window --------------------------------------------------------------------------------
from types import SimpleNamespace  # noqa: E402

from wisp.middleware import ModelCall  # noqa: E402
from wisp.middleware import context_window as CW  # noqa: E402


def a_tool(name: str, desc: str = "does a thing") -> dict:
    return {"type": "function", "function": {"name": name, "description": desc,
                                             "parameters": {"type": "object", "properties": {}}}}


def history(turns: int, size: int = 400, last: str = "现在呢？") -> list[dict]:
    """A system prompt, earlier turns each with a tool call and its result, then the current user turn."""
    msgs = [{"role": "system", "content": "You are Wise."}]
    for i in range(turns):
        msgs += [{"role": "user", "content": f"q{i}"},
                 {"role": "assistant", "content": "", "tool_calls": [
                     {"id": f"c{i}", "type": "function", "function": {"name": "web_fetch", "arguments": "{}"}}]},
                 {"role": "tool", "tool_call_id": f"c{i}", "name": "web_fetch", "content": "x" * size},
                 {"role": "assistant", "content": f"a{i}"}]
    return msgs + [{"role": "user", "content": last}]


def tokens(msgs) -> int:
    return sum(CW.message_tokens(m) for m in msgs)


def window_for(budget: int) -> int:
    w = budget
    while w - CW.reserve(w) < budget:
        w += 1
    return w


def paired(msgs) -> bool:
    """Every tool call is followed by its result, and every result answers a call just before it."""
    for i, m in enumerate(msgs):
        if m.get("tool_calls"):
            ids = set()
            for r in msgs[i + 1:]:
                if r.get("role") != "tool":
                    break
                ids.add(r["tool_call_id"])
            if {tc["id"] for tc in m["tool_calls"]} != ids:
                return False
        if m.get("role") == "tool" and not (msgs[i - 1].get("tool_calls") or msgs[i - 1].get("role") == "tool"):
            return False
    return True


class Innermost:
    """The model call at the bottom of the pipeline: records what was sent, raises the scripted errors first."""

    def __init__(self, *errors):
        self.sent, self.errors = [], list(errors)

    async def __call__(self, call):
        self.sent.append((call.messages, call.tools))
        if self.errors:
            raise self.errors.pop(0)
        return BrainReply("ok")


def window_brain(window: int = 0):
    return SimpleNamespace(name="w", label="w", context_window=window)


def context_logs(s) -> list[str]:
    return [r["summary"] for r in s.db.all("SELECT summary FROM activity WHERE kind='context' ORDER BY id")]


def test_tokens_are_estimated_without_assuming_english():
    assert CW.estimate("abcd" * 10) == 10
    zh = "上下文窗口" * 10
    assert CW.estimate(zh) == len(zh) > len(zh) / 4
    assert CW.estimate("") == 0 and CW.estimate("ab你") == 2
    call = {"role": "assistant", "content": "", "tool_calls": [
        {"id": "c", "type": "function", "function": {"name": "write_file", "arguments": "{}"}}]}
    big = {**call, "tool_calls": [{"id": "c", "type": "function",
                                   "function": {"name": "write_file", "arguments": json.dumps({"text": "x" * 4000})}}]}
    assert CW.message_tokens(big) >= CW.message_tokens(call) + 1000  # tool call arguments are sent and counted
    assert CW.message_tokens({**call, "reasoning_content": "想" * 500}) == CW.message_tokens(call) + 500
    assert CW.reserve(8000) == 2048 and CW.reserve(128000) == 16000


async def test_a_request_that_fits_without_its_tools_but_not_with_them_is_trimmed(cfg):
    s = Stack(cfg)
    msgs = history(6)
    before = json.loads(json.dumps(msgs))
    tools = [a_tool(f"t{i}", "describes a tool at some length " * 20) for i in range(4)]
    t = CW.tool_tokens(tools)
    budget = tokens(msgs) + t // 2  # the messages alone fit; with the schemas they don't
    rec, call = Innermost(), ModelCall(msgs, tools, window_brain(window_for(budget)))
    assert (await s.agent.pipeline.call_model(call, rec)).content == "ok"
    sent = rec.sent[0][0]
    assert tokens(sent) + t <= budget and sent[-1] == msgs[-1] and sent[0] == msgs[0]
    assert paired(sent) and call.meta["context_window"]["trimmed"] > 0
    assert msgs == before  # the caller's list and dicts are untouched
    assert any("Trimmed the prompt" in x for x in context_logs(s))


async def test_hidden_deferred_schemas_are_not_counted(cfg):
    s = Stack(dataclasses.replace(cfg, defer_tools=True))
    tools = [t.schema() for t in s.agent.tools.values()]
    shown = [t for t in tools if t["function"]["name"] not in D.DEFERRED]
    msgs = history(4)
    margin = 20
    assert CW.tool_tokens(tools) - CW.tool_tokens(shown) > margin
    rec = Innermost()
    call = ModelCall(msgs, tools, window_brain(window_for(tokens(msgs) + CW.tool_tokens(shown) + margin)))
    await s.agent.pipeline.call_model(call, rec)
    sent_msgs, sent_tools = rec.sent[0]
    assert sent_msgs is msgs and "context_window" not in call.meta  # it fits with the tools actually sent
    assert {t["function"]["name"] for t in sent_tools} == {t["function"]["name"] for t in shown}


async def test_a_schema_that_cannot_be_serialized_is_skipped_not_the_catalog(cfg):
    bad = {"type": "function", "function": {"name": "bad", "description": "x", "parameters": {"default": object()}}}
    good = [a_tool("a"), a_tool("b")]
    assert CW.tool_tokens(good + [bad]) == CW.tool_tokens(good) > 0
    s = Stack(cfg)
    rec, msgs = Innermost(), history(4)
    # The messages fit, the good schemas don't: a trim proves they were counted even with the bad one in the list
    # (had counting failed, the request would have gone out as it is).
    call = ModelCall(msgs, good + [bad], window_brain(window_for(tokens(msgs) + CW.tool_tokens(good) // 2)))
    await s.agent.pipeline.call_model(call, rec)
    assert len(rec.sent) == 1 and rec.sent[0][0] != msgs and "context_window" in call.meta


async def test_trimming_never_touches_the_callers_messages(cfg):
    s = Stack(cfg)
    msgs = history(5, size=2000)
    before = json.loads(json.dumps(msgs))
    rec = Innermost()
    await s.agent.pipeline.call_model(ModelCall(msgs, [], window_brain(window_for(600))), rec)
    assert msgs == before and rec.sent[0][0] != msgs and rec.sent[0][0][-1] == msgs[-1]
    assert paired(rec.sent[0][0])


async def test_fixed_overhead_over_the_budget_passes_through_and_warns_once(cfg):
    s = Stack(cfg)
    msgs = [{"role": "system", "content": "规" * 5000}] + history(3)[1:]
    rec = Innermost()
    brain = window_brain(window_for(3000))
    for _ in range(2):
        await s.agent.pipeline.call_model(ModelCall(msgs, [a_tool("a")], brain), rec)
    assert [m for m, _ in rec.sent] == [msgs, msgs] and all(m is msgs for m, _ in rec.sent)
    assert len([x for x in context_logs(s) if x.startswith("Warning")]) == 1
    await s.agent.pipeline.call_model(ModelCall(msgs, [a_tool("a")], window_brain(window_for(3500))), rec)
    assert len([x for x in context_logs(s) if x.startswith("Warning")]) == 2  # a new budget is a new warning


async def test_a_context_overflow_is_retried_once_smaller_and_the_window_is_learned(cfg):
    s = Stack(cfg)
    msgs = history(8, size=2000)
    limit = 6144
    err = status_error(400, json.dumps({"error": {"message": f"This model's maximum context length is {limit} "
                                                             "tokens. Please reduce the length of the messages."}}))
    rec, brain = Innermost(err), window_brain(0)
    tools = [a_tool("a")]
    call = ModelCall(msgs, tools, brain)
    assert (await s.agent.pipeline.call_model(call, rec)).content == "ok"
    assert len(rec.sent) == 2 and rec.sent[0][0] is msgs
    retry = rec.sent[1][0]
    assert tokens(retry) + CW.tool_tokens(tools) <= limit - CW.reserve(limit)
    assert retry[-1] == msgs[-1] and paired(retry) and call.meta["context_window"]["retry"]
    assert brain.context_window == limit and any("Learned" in x for x in context_logs(s))
    # From now on the window is known: the next call is trimmed before it is sent.
    rec2 = Innermost()
    await s.agent.pipeline.call_model(ModelCall(msgs, tools, brain), rec2)
    assert len(rec2.sent) == 1 and tokens(rec2.sent[0][0]) < tokens(msgs)


async def test_a_llama_cpp_overflow_is_parsed_and_scaled_to_the_providers_count(cfg):
    body = json.dumps({"error": {"code": 400, "message": "the request exceeds the available context size, try "
                                                         "increasing it", "type": "exceed_context_size_error",
                                 "n_prompt_tokens": 9000, "n_ctx": 4096}})
    assert CW.stated(body) == (4096, 9000, True) and CW.overflowed(status_error(400, body))
    s = Stack(cfg)
    msgs = history(8, size=2000)
    rec, brain = Innermost(status_error(400, body)), window_brain()
    await s.agent.pipeline.call_model(ModelCall(msgs, [], brain), rec)
    assert len(rec.sent) == 2
    # The provider counted 9000 where we estimated tokens(msgs): the target is in our units, and so is the window
    # it learns (the guard compares it with our estimates).
    assert tokens(rec.sent[1][0]) <= (4096 - CW.reserve(4096)) * tokens(msgs) / 9000
    assert brain.context_window == int(4096 * tokens(msgs) / 9000) < 4096


async def test_when_the_tools_leave_no_room_the_retry_is_sized_without_them(cfg):
    s = Stack(cfg)
    msgs = history(8, size=2000)
    tools = [a_tool(f"t{i}", "a long tool description " * 40) for i in range(12)]
    t = CW.tool_tokens(tools)
    limit = 4096
    assert t > limit - CW.reserve(limit)  # the schemas alone exceed what the limit leaves
    body = json.dumps({"error": {"type": "exceed_context_size_error", "n_ctx": limit,
                                 "n_prompt_tokens": tokens(msgs) + t}})  # the provider counts like we do
    rec = Innermost(status_error(400, body))
    assert (await s.agent.pipeline.call_model(ModelCall(msgs, tools, window_brain()), rec)).content == "ok"
    assert len(rec.sent) == 2 and tokens(rec.sent[1][0]) <= limit - CW.reserve(limit)


async def test_an_overflow_that_states_no_limit_aims_at_sixty_percent(cfg):
    s = Stack(cfg)
    msgs = history(8, size=2000)
    rec, brain = Innermost(status_error(413, '{"error": {"message": "Prompt is too long"}}')), window_brain()
    await s.agent.pipeline.call_model(ModelCall(msgs, [a_tool("a")], brain), rec)
    assert len(rec.sent) == 2 and tokens(rec.sent[1][0]) <= tokens(msgs) * CW.NO_LIMIT_SHARE
    assert brain.context_window == 0


async def test_a_current_turn_too_big_on_its_own_re_raises_without_a_second_request(cfg):
    s = Stack(cfg)
    msgs = history(2, size=100, last="字" * 5000)
    rec = Innermost(status_error(400, "This model's maximum context length is 4096 tokens."))
    with pytest.raises(httpx.HTTPStatusError):
        await s.agent.pipeline.call_model(ModelCall(msgs, [], window_brain()), rec)
    assert len(rec.sent) == 1 and any("not retrying" in x for x in context_logs(s))


async def test_a_bad_request_that_is_not_an_overflow_is_not_retried(cfg):
    s = Stack(cfg)
    rec = Innermost(status_error(400, '{"error": {"message": "invalid tool schema"}}'))
    with pytest.raises(httpx.HTTPStatusError):
        await s.agent.pipeline.call_model(ModelCall(history(8, size=2000), [], window_brain()), rec)
    assert len(rec.sent) == 1 and CW.overflowed(status_error(401, "context length")) is None


def test_the_context_window_comes_from_presets_env_and_tiers(monkeypatch):
    from wisp.app import _one_brain
    from wisp.config import Config
    for k in ("WISP_LLM_CONTEXT_WINDOW", "WISP_PLANNER_CONTEXT_WINDOW", "WISP_EXECUTOR_CONTEXT_WINDOW"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "k")  # a tier needs its own; the machine may have none
    assert Config(brain="deepseek", llm_api_key="k").llm_settings()["context_window"] == 128000
    assert Config(brain="openai").llm_settings()["context_window"] == 0
    monkeypatch.setenv("WISP_LLM_CONTEXT_WINDOW", "32768")
    main = Config(brain="deepseek", llm_api_key="k", planner="openai", executor="openai")
    assert main.llm_settings()["context_window"] == 32768  # explicit wins over the preset
    monkeypatch.setenv("WISP_PLANNER_CONTEXT_WINDOW", "65536")
    assert main.role_config("planner").llm_context_window == 65536
    # The main window describes the main brain's model: an openai tier under a deepseek main keeps its own preset...
    assert main.role_config("executor").llm_context_window == 0
    assert main.role_config("executor").llm_settings()["context_window"] == 0
    # ...while a tier of the main brain's own kind falls back to the main value.
    same = Config(brain="openai", executor="openai")
    assert same.role_config("executor").llm_context_window == 32768
    monkeypatch.delenv("WISP_PLANNER_CONTEXT_WINDOW")
    assert Config(brain="openai", planner="deepseek", llm_api_key="k").role_config(
        "planner").llm_settings()["context_window"] == 128000  # not the local model's 32768
    assert _one_brain(Config(brain="openai")).context_window == 32768


def test_the_providers_prompt_count_is_read_with_or_without_the_tools():
    assert CW.stated("This model's maximum context length is 8192 tokens. However, your messages resulted in 9000 "
                     "tokens (8000 in the messages, 1000 in the functions).") == (8192, 9000, True)
    assert CW.stated("This model's maximum context length is 8192 tokens. However, you requested 9500 tokens (8000 "
                     "in the messages, 1500 in the completion).") == (8192, 8000, False)
    assert CW.stated("too long") == (0, 0, True)
    assert CW.overflowed(status_error(400, '{"error": "请求超出模型上下文长度"}'))


def test_a_tool_call_is_never_split_from_its_results_at_any_limit():
    msgs = history(5, size=2000)
    for lim in range(1, tokens(msgs) + 1):
        out, *_ = CW.trim(msgs, lim)
        assert paired(out) and out[-1] == msgs[-1] and out[0] == msgs[0], lim


async def test_the_current_turn_and_every_system_message_are_kept_whole(cfg):
    s = Stack(cfg)
    older = history(6, size=2000)[:-1]
    older.insert(9, {"role": "system", "content": "A note from an earlier step."})
    turn = [{"role": "user", "content": "整理一下这些文件"}]
    for i in range(3):
        turn += [{"role": "assistant", "content": "", "tool_calls": [
                     {"id": f"n{i}", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}]},
                 {"role": "tool", "tool_call_id": f"n{i}", "name": "read_file", "content": "y" * 1200}]
    turn.append({"role": "system", "content": "You have called read_file three times."})
    msgs = older + turn
    rec = Innermost()
    await s.agent.pipeline.call_model(ModelCall(msgs, [], window_brain(window_for(tokens(turn) + 100))), rec)
    sent = rec.sent[0][0]
    assert sent[-len(turn):] == turn and paired(sent)
    assert [m for m in sent if m["role"] == "system"] == [m for m in msgs if m["role"] == "system"]
    assert len(sent) < len(msgs)


async def test_a_request_folded_in_while_another_is_answered_keeps_both(cfg):
    """The chat loop appends a new message to a run still answering an earlier one: both are current."""
    s = Stack(cfg)
    msgs = history(4, size=2000)[:-1] + [
        {"role": "user", "content": "A: 把报告写完"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "w", "type": "function", "function": {"name": "web_fetch", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "w", "name": "web_fetch", "content": "z" * 800},
        {"role": "user", "content": "B: 也抄送我"}]
    assert CW.current(msgs) == len(msgs) - 4
    rec = Innermost()
    await s.agent.pipeline.call_model(ModelCall(msgs, [], window_brain(window_for(tokens(msgs[-4:]) + 50))), rec)
    sent = rec.sent[0][0]
    assert sent[-4:] == msgs[-4:] and len(sent) < len(msgs) and paired(sent)


async def test_still_over_after_trimming_is_sent_trimmed_and_said_once(cfg):
    s = Stack(cfg)
    msgs = history(4, size=2000, last="字" * 3000)
    brain = window_brain(window_for(2500))
    assert CW.floor(msgs) > 2500
    rec = Innermost()
    for _ in range(2):
        await s.agent.pipeline.call_model(ModelCall(msgs, [], brain), rec)
    for sent, _ in rec.sent:
        assert len(sent) < len(msgs) and paired(sent) and sent[-1] == msgs[-1] and sent[0] == msgs[0]
    assert len([x for x in context_logs(s) if x.startswith("Still over")]) == 1


async def test_a_retry_that_overflows_too_is_not_retried_again(cfg):
    s = Stack(cfg)
    err = "This model's maximum context length is 6144 tokens."
    rec = Innermost(status_error(400, err), status_error(400, err))
    with pytest.raises(httpx.HTTPStatusError):
        await s.agent.pipeline.call_model(ModelCall(history(8, size=2000), [], window_brain()), rec)
    assert len(rec.sent) == 2


async def test_a_configured_window_is_not_overwritten_by_an_error(cfg):
    s = Stack(cfg)
    brain = window_brain(100_000)
    rec = Innermost(status_error(400, "This model's maximum context length is 6144 tokens."))
    await s.agent.pipeline.call_model(ModelCall(history(8, size=2000), [], brain), rec)
    assert len(rec.sent) == 2 and brain.context_window == 100_000


async def test_the_retry_is_smaller_than_a_request_the_guard_already_trimmed(cfg):
    """Known window, a large tool catalog: the guard trims to budget - tools; the provider (counting more than we do)
    still overflows, and sizing the retry without the tools must not put the dropped history back."""
    s = Stack(cfg)
    msgs = history(8, size=2000)
    tools = [a_tool(f"t{i}", "a long tool description " * 40) for i in range(20)]
    t = CW.tool_tokens(tools)
    window = window_for(t + 300)
    brain = window_brain(window)
    first = CW.trim(msgs, window - CW.reserve(window) - t)[3]
    counted = int((first + t) * 1.2)
    room = (window - CW.reserve(window)) * (first + t) / counted
    assert room - t < CW.floor(msgs) and room > first  # the without-tools size would be bigger than what failed
    body = json.dumps({"error": {"type": "exceed_context_size_error", "n_ctx": window, "n_prompt_tokens": counted}})
    rec = Innermost(status_error(400, body))
    assert (await s.agent.pipeline.call_model(ModelCall(msgs, tools, brain), rec)).content == "ok"
    assert len(rec.sent) == 2 and tokens(rec.sent[0][0]) == first
    assert tokens(rec.sent[1][0]) <= first * CW.NO_LIMIT_SHARE and paired(rec.sent[1][0])


async def test_a_no_limit_overflow_after_a_trim_aims_at_sixty_percent_of_what_was_sent(cfg):
    s = Stack(cfg)
    msgs = history(8, size=2000)
    rec = Innermost(status_error(413, '{"error": {"message": "Prompt is too long"}}'))
    await s.agent.pipeline.call_model(ModelCall(msgs, [], window_brain(window_for(1500))), rec)
    first, retry = (tokens(m) for m, _ in rec.sent)
    assert first < tokens(msgs) and retry <= first * CW.NO_LIMIT_SHARE


def test_the_tool_count_is_cached_per_list_contents(monkeypatch):
    counted = []
    real = CW.tool_tokens
    monkeypatch.setattr(CW, "tool_tokens", lambda tools: counted.append(1) or real(tools))
    mw = CW.ContextWindow()
    first = mw.tools_cost([a_tool("a"), a_tool("b")])
    assert mw.tools_cost([a_tool("a"), a_tool("b")]) == first and len(counted) == 1  # rebuilt dicts, same content
    bigger = a_tool("b")
    bigger["function"]["parameters"]["properties"] = {f"p{i}": {"type": "string", "description": "某个参数"}
                                                      for i in range(30)}
    assert mw.tools_cost([a_tool("a"), bigger]) > first and len(counted) == 2  # same name and description
