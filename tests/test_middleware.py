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
                                        "private_memory", "context_budget", "tool_output", "loop_detection",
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
