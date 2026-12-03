"""Prompt layout for the model's prefix cache: stable first, the clock after the history, append-only in a run."""
from conftest import ScriptedBrain, Stack, calls
from wisp.brain import BrainReply, cached_tokens


def test_system_prompt_does_not_change_with_the_clock(stack):
    before = stack.agent.system_prompt()
    stack.db.clock.now = lambda real=stack.db.clock.now: real() + 3 * 3600  # three hours later
    assert stack.agent.system_prompt() == before and "Now:" not in before
    assert "Now:" in stack.agent.now_text()


async def test_chat_requests_only_append(cfg):
    brain = ScriptedBrain([calls(("goal_list", {})), BrainReply("first"), BrainReply("second")])
    s = Stack(cfg, brain)
    await s.agent.send(s.main, "list my goals")
    await s.idle()
    await s.agent.send(s.main, "thanks")
    await s.idle()
    first, second, third = brain.seen[:3]
    assert second[:len(first)] == first  # the tool loop only appends: the whole first request stays cached
    now_at = next(i for i, m in enumerate(first) if m["role"] == "system" and m["content"].startswith("Now:"))
    assert now_at > 0 and first[now_at + 1]["content"] == "list my goals"  # the clock sits after the history
    assert third[:now_at] == first[:now_at]  # the next request shares everything before the clock


async def test_background_run_keeps_the_system_prompt_first_and_stable(stack):
    brain = ScriptedBrain([BrainReply("NOTHING NEW"), BrainReply("NOTHING NEW")])
    stack.agent.brain = brain
    await stack.agent.run_background("check things")
    await stack.agent.run_background("check things")
    a, b = brain.seen[:2]
    assert a[0] == b[0] and a[1]["content"].startswith("Now:") and a[2]["content"] == "check things"


def test_cached_tokens_from_either_api_shape():
    assert cached_tokens({"prompt_tokens": 900, "prompt_cache_hit_tokens": 640, "prompt_cache_miss_tokens": 260}) == 640
    assert cached_tokens({"prompt_tokens": 900, "prompt_tokens_details": {"cached_tokens": 512}}) == 512
    assert cached_tokens({"prompt_tokens": 900}) == 0 and cached_tokens({"prompt_cache_hit_tokens": None}) == 0


async def test_cache_hits_are_recorded_and_not_double_counted(cfg):
    brain = ScriptedBrain([BrainReply("hi", usage={"prompt_tokens": 1000, "completion_tokens": 10}, cached_tokens=768)])
    s = Stack(cfg, brain)
    await s.agent.send(s.main, "hello")
    await s.idle()
    row = s.db.one("SELECT * FROM brain_usage ORDER BY id DESC LIMIT 1")
    assert row["cached_tokens"] == 768 and row["prompt_tokens"] == 1000


# -- things the user removed stay removed; Wise's own background copies never queue approvals ------------------
async def test_lists_say_what_the_user_removed(cfg):
    from fastapi.testclient import TestClient
    from wisp.app import create_app
    from wisp.tools import RunContext, create_task
    from wisp import reminders
    app = create_app(cfg)
    with TestClient(app, headers={"X-Wisp": "1"}) as c:
        db = app.state.db
        tid = create_task(db, "Morning mail digest", "y", None, at="8:00")
        rid = reminders.add(db, "stretch", "+5m")["id"]
        assert c.delete(f"/api/tasks/{tid}").json()["ok"] and c.delete(f"/api/reminders/{rid}").json()["ok"]
        agent = app.state.agent
        ctx = RunContext(db, agent.bus, agent.sentinel, cfg.workspace, "r", db.main_thread_id)
        tasks = await agent.tools["task_list"].handler(ctx, {})
        assert "Removed recently" in tasks and "Morning mail digest" in tasks and "never set them up again" in tasks
        assert "stretch" in await agent.tools["reminder_list"].handler(ctx, {})


async def test_own_initiative_runs_never_queue_approvals(stack):
    from conftest import calls
    brain = ScriptedBrain([calls(("memory_write", {"content": "- likes tea"})), BrainReply("NOTHING")])
    stack.agent.brain = brain
    await stack.agent.background("look back", untrusted=True, on_ctx=lambda c: setattr(c, "no_asks", True))
    assert not stack.db.all("SELECT * FROM approvals")
    tool_msg = [m for m in brain.seen[-1] if m["role"] == "tool"][-1]["content"]
    assert tool_msg.startswith("NOT ALLOWED")


def test_lookback_and_checkin_run_without_asks():
    import inspect
    from wisp import checkin, lookback
    assert 'setattr(c, "no_asks", True)' in inspect.getsource(lookback.LookBack.run)
    assert 'setattr(c, "no_asks", True)' in inspect.getsource(checkin)
