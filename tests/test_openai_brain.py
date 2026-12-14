import json

import httpx

from conftest import Stack
from wisp.brain import OpenAIBrain


def fake_llm(script):
    """A MockTransport that plays back OpenAI chat-completions responses and records requests."""
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append(body)
        msg = script[min(len(seen) - 1, len(script) - 1)]
        return httpx.Response(200, json={"choices": [{"message": msg}]})

    return httpx.MockTransport(handler), seen


async def test_parses_tool_calls_and_strips_thinking():
    transport, seen = fake_llm([{"content": "<think>hmm</think>On it.", "tool_calls": [
        {"id": "c1", "type": "function", "function": {"name": "calendar_list", "arguments": '{"days": 2}'}},
        {"id": "c2", "type": "function", "function": {"name": "goal_list", "arguments": "not json"}}]}])
    brain = OpenAIBrain("http://llm.test/v1", "qwen", transport=transport)
    r = await brain.complete([{"role": "user", "content": "hi"}], [{"type": "function", "function": {"name": "x"}}])
    assert r.content == "On it."
    assert [(c.id, c.name, c.arguments) for c in r.tool_calls] == [
        ("c1", "calendar_list", {"days": 2}), ("c2", "goal_list", {"_raw": "not json"})]
    assert seen[0]["model"] == "qwen" and seen[0]["tool_choice"] == "auto"


async def test_full_agent_loop_with_openai_brain(cfg):
    transport, seen = fake_llm([
        {"content": None, "tool_calls": [{"id": "t1", "type": "function", "function": {
            "name": "memory_write", "arguments": json.dumps({"content": "Prefers mornings"})}}]},
        {"content": "Noted — mornings it is."},
    ])
    s = Stack(cfg, OpenAIBrain("http://llm.test/v1", "qwen", transport=transport))
    await s.agent.send(s.main, "I prefer mornings, remember that")
    await s.idle()
    assert s.agent_texts()[-1] == "Noted — mornings it is."
    second = seen[1]["messages"]
    assert second[-2]["tool_calls"][0]["id"] == "t1"
    assert second[-1] == {"role": "tool", "tool_call_id": "t1", "name": "memory_write",
                          "content": "Saved to memory (user.md)."}
    assert len(seen[0]["tools"]) >= 20
    assert "Prefers mornings" in (cfg.workspace / "memory" / "user.md").read_text(encoding="utf-8")


async def test_llm_errors_surface_as_notice(cfg):
    transport = httpx.MockTransport(lambda r: httpx.Response(500, json={"error": "boom"}))
    s = Stack(cfg, OpenAIBrain("http://llm.test/v1", "qwen", transport=transport))
    waits = []

    async def no_wait(t):
        waits.append(t)
    s.agent.pipeline.get("model_retry").sleep = no_wait  # a 500 is retried (wisp/middleware/model_retry.py)
    await s.agent.send(s.main, "hello")
    await s.idle()
    last = s.msgs()[-1]
    assert last["kind"] == "notice" and "HTTP 500" in last["content"] and len(waits) == 2
