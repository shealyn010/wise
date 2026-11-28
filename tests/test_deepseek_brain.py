"""DeepSeek API preset (WISP_BRAIN=deepseek) and reasoning_content replay."""
import json

import httpx
import pytest

from conftest import Stack
from wisp.app import make_brain
from wisp.brain import OpenAIBrain
from wisp.config import Config

ENV = ("WISP_BRAIN", "WISP_LLM_BASE_URL", "WISP_LLM_MODEL", "WISP_LLM_API_KEY", "DEEPSEEK_API_KEY")


@pytest.fixture
def env(monkeypatch):
    for k in ENV:
        monkeypatch.delenv(k, raising=False)
    return monkeypatch


def fake_llm(script):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append({"url": str(request.url), "auth": request.headers.get("authorization"),
                     "body": json.loads(request.content)})
        msg = script[min(len(seen) - 1, len(script) - 1)]
        return httpx.Response(200, json={"choices": [{"message": msg}]})

    return httpx.MockTransport(handler), seen


def test_deepseek_preset_defaults(env, tmp_path):
    env.setenv("WISP_BRAIN", "deepseek")
    env.setenv("DEEPSEEK_API_KEY", "sk-test-123")
    brain = make_brain(Config(data_dir=tmp_path))
    assert isinstance(brain, OpenAIBrain)
    assert (brain.base_url, brain.model, brain.api_key) == ("https://api.deepseek.com", "deepseek-v4-pro",
                                                            "sk-test-123")
    assert brain.reasoning_replay and brain.name == "deepseek"


def test_deepseek_explicit_overrides_win(env, tmp_path):
    env.setenv("WISP_BRAIN", "deepseek")
    env.setenv("DEEPSEEK_API_KEY", "sk-from-deepseek-env")
    env.setenv("WISP_LLM_API_KEY", "sk-explicit")
    env.setenv("WISP_LLM_MODEL", "deepseek-v4-flash")
    brain = make_brain(Config(data_dir=tmp_path))
    assert (brain.model, brain.api_key) == ("deepseek-v4-flash", "sk-explicit")


def test_deepseek_without_key_fails_clearly(env, tmp_path):
    env.setenv("WISP_BRAIN", "deepseek")
    with pytest.raises(ValueError, match="DEEPSEEK_API_KEY"):
        make_brain(Config(data_dir=tmp_path))


def test_openai_defaults_unchanged(env, tmp_path):
    env.setenv("WISP_BRAIN", "openai")
    brain = make_brain(Config(data_dir=tmp_path))
    assert (brain.base_url, brain.model, brain.api_key) == ("http://127.0.0.1:8080/v1", "local", "none")
    assert not brain.reasoning_replay and brain.name == "openai"
    # The local brain never needs a key, even if DEEPSEEK_API_KEY is around.
    env.setenv("DEEPSEEK_API_KEY", "sk-should-not-leak")
    assert make_brain(Config(data_dir=tmp_path)).api_key == "none"


async def test_reasoning_is_replayed_to_deepseek(cfg):
    transport, seen = fake_llm([
        {"content": "", "reasoning_content": "The user wants this remembered.", "tool_calls": [
            {"id": "t1", "type": "function", "function": {
                "name": "memory_write", "arguments": json.dumps({"content": "Prefers mornings"})}}]},
        {"content": "Noted.", "reasoning_content": "Done."},
    ])
    brain = OpenAIBrain("https://api.deepseek.com", "deepseek-v4-pro", "sk-x", transport=transport,
                        reasoning_replay=True, name="deepseek")
    s = Stack(cfg, brain)
    s.agent.post_message(s.main, "user", "text", "hi")
    s.agent.post_message(s.main, "agent", "text", "Hello!")  # an older assistant turn in the history
    await s.agent.send(s.main, "I prefer mornings, remember that")
    await s.idle()
    assert s.agent_texts()[-1] == "Noted."
    assert seen[0]["url"] == "https://api.deepseek.com/chat/completions"
    assert seen[0]["auth"] == "Bearer sk-x"
    second = seen[1]["body"]["messages"]
    assistants = [m for m in second if m["role"] == "assistant"]
    # Every replayed assistant message carries the field; the tool-call turn carries the real reasoning.
    assert all("reasoning_content" in m for m in assistants)
    assert assistants[-1]["tool_calls"][0]["id"] == "t1"
    assert assistants[-1]["reasoning_content"] == "The user wants this remembered."
    assert assistants[0]["reasoning_content"] == ""
    # Reasoning is never shown to the user or stored as a message.
    assert not any("The user wants this remembered" in m["content"] for m in s.msgs())


async def test_reasoning_not_sent_to_local_endpoint(cfg):
    """llama-server also returns reasoning_content; Wisp keeps sending it exactly what it sent before."""
    transport, seen = fake_llm([
        {"content": None, "reasoning_content": "thinking…", "tool_calls": [
            {"id": "t1", "type": "function", "function": {"name": "goal_list", "arguments": "{}"}}]},
        {"content": "Here are your goals."},
    ])
    s = Stack(cfg, OpenAIBrain("http://llm.test/v1", "qwen", transport=transport))
    await s.agent.send(s.main, "list my goals")
    await s.idle()
    assert all("reasoning_content" not in m for m in seen[1]["body"]["messages"])


async def test_background_run_replays_reasoning(cfg):
    transport, seen = fake_llm([
        {"content": "", "reasoning_content": "Check the inbox first.", "tool_calls": [
            {"id": "b1", "type": "function", "function": {"name": "goal_list", "arguments": "{}"}}]},
        {"content": "NOTHING NEW"},
    ])
    brain = OpenAIBrain("https://api.deepseek.com", "deepseek-v4-pro", "sk-x", transport=transport,
                        reasoning_replay=True, name="deepseek")
    s = Stack(cfg, brain)
    assert await s.agent.run_background("Check on: goals") == "NOTHING NEW"
    tool_turn = [m for m in seen[1]["body"]["messages"] if m.get("tool_calls")][0]
    assert tool_turn["reasoning_content"] == "Check the inbox first."
