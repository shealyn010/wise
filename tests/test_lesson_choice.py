"""Which lessons go with a request (wisp/lesson_choice.py): the configured model decides, within a budget, and nothing
breaks when it can't."""
import asyncio
import dataclasses
import json

import pytest

from conftest import ScriptedBrain, Stack
from wisp import experience as X
from wisp import lesson_choice as C
from wisp.brain import BrainReply
from wisp.memory import recall

SHOWN = "## Lessons from your earlier attempts"
RULE = "统计花费时要减去退款和别人转来的钱。"


def stack(cfg, *choices, brain=None):
    brain = brain or ScriptedBrain([BrainReply("好的")] * 9, choices=choices)
    return Stack(dataclasses.replace(cfg, reflection=True), brain)


def add(db, text=RULE, trigger="消费汇总 支出统计", asked="这个月吃饭一共花了多少钱", status="active", untrusted=False, tainted=False):
    lid = X.add(db, text, trigger, "t", "t", untrusted, tainted, asked=asked)
    db.update("experiences", lid, status=status)
    return lid


async def ask(s, text="我这阵子在奶茶上砸了多少银子啊"):
    await s.agent.send(s.main, text)
    await s.idle()
    await s.agent.wait_hooks()
    return "\n".join(m["content"] for m in s.agent.brain.seen[-1] if m["role"] == "system" and SHOWN in m["content"])


def used(s):
    return [r["experience_id"] for r in s.db.all("SELECT experience_id FROM experience_uses ORDER BY id")]


async def test_the_model_finds_a_lesson_that_shares_no_word_with_the_request(cfg):
    s = stack(cfg, '{"use": ["1"]}')
    lid = add(s.db)
    assert X.retrieve(s.db, "我这阵子在奶茶上砸了多少银子啊") == []  # by words: nothing
    assert RULE in await ask(s)
    assert used(s) == [lid]


async def test_the_models_no_is_final(cfg):
    s = stack(cfg, '{"use": []}')
    add(s.db)
    assert len(X.retrieve(s.db, "这个月吃饭花了多少钱")) == 1
    assert await ask(s, "这个月吃饭花了多少钱") == ""
    assert used(s) == []


@pytest.mark.parametrize("setup", ["none", "retired", "empty request"])
async def test_no_call_when_there_is_nothing_to_choose(cfg, setup):
    s = stack(cfg)
    if setup != "none":
        add(s.db, status="retired" if setup == "retired" else "active")
    await ask(s, "。。。" if setup == "empty request" else "这个月吃饭花了多少钱")
    assert s.agent.brain.choice_seen == []


async def test_no_call_when_learning_is_off_which_is_the_default(cfg):
    from wisp.config import Config
    assert Config().reflection is False
    s = Stack(cfg, ScriptedBrain([BrainReply("好的")]))
    add(s.db)
    await ask(s, "这个月吃饭花了多少钱")
    assert s.agent.brain.choice_seen == [] and used(s) == []


@pytest.mark.parametrize("reply", ["", "ACCEPT", "not json", '{"use": "1"}', '{"use": ["99"]}', '{"lessons": []}', '[1]', "null",
                                   '{"use": [{"id": 1}]}', '{"use": [true]}', RuntimeError("503"), "hang"])
async def test_a_failed_choice_falls_back_to_matching_by_words(cfg, monkeypatch, reply):
    monkeypatch.setattr(C, "TIMEOUT", 0.05)

    async def go(messages):
        if reply == "hang":
            await asyncio.Event().wait()
        if isinstance(reply, Exception):
            raise reply
        return BrainReply(reply)
    s = stack(cfg, go)
    lid = add(s.db)
    assert RULE in await ask(s, "这个月吃饭花了多少钱")
    assert used(s) == [lid] and s.agent_texts()[-1] == "好的"
    note = s.db.one("SELECT summary FROM activity WHERE kind='experience' ORDER BY id DESC LIMIT 1")["summary"]
    assert "by words" in note and RULE not in note


@pytest.mark.parametrize("reply", ['{"use": [1]}', '```json\n{"use": ["1"]}\n```', '好的：{"use": ["1", "1", "7"]}'])
async def test_small_slips_in_the_format_are_understood(cfg, reply):
    s = stack(cfg, reply)
    add(s.db)
    assert RULE in await ask(s)


async def test_stopping_the_run_is_not_swallowed(cfg):
    async def hang(messages):
        await asyncio.Event().wait()
    s = stack(cfg, hang)
    add(s.db)
    task = asyncio.create_task(C.choose(s.agent, "这个月吃饭花了多少钱"))
    await asyncio.sleep(0.02)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_a_small_library_is_offered_whole(cfg):
    s = stack(cfg, '{"use": []}')
    for i in range(5):
        add(s.db, f"第{i}类事情要先核对原始记录{'甲乙丙丁戊'[i] * 6}", f"主题{i}", f"请求{'甲乙丙丁戊'[i] * 5}")
    await ask(s)
    [seen] = s.agent.brain.choice_seen
    assert all(f"第{i}类" in seen[0]["content"] for i in range(5)) and "奶茶" in seen[1]["content"]


def crowd(db, n, long=False):
    """n lessons about other things, with the one that matters stored first (the oldest)."""
    want = add(db)
    now = db.clock.now()
    for i in range(n):
        db.insert("experiences", created=now, updated=now, text=f"编号{i}：" + ("细节" * 70 if long else "先看日志再改配置"),
                  trigger=f"部署 {i}", asked=f"服务器{i}号怎么重启", status="active")
    return want


@pytest.mark.parametrize("n, long", [(200, False), (60, True)])
async def test_a_big_library_is_narrowed_by_the_existing_search_within_the_budget(cfg, n, long):
    s = stack(cfg, lambda m: BrainReply('{"use": []}'))
    want = crowd(s.db, n, long)
    rows = C.candidates(s.db, "这个月吃饭和打车花了多少钱")
    assert want in [r["id"] for r in rows] and 1 < len(rows) <= C.CANDIDATES
    listed = "\n".join(C.entry(i, r) for i, r in enumerate(rows, 1))
    assert recall.tokens(listed) <= C.BUDGET
    await ask(s, "这个月吃饭和打车花了多少钱" + "，还有别的" * 2000)
    whole = sum(recall.tokens(m["content"]) for m in s.agent.brain.choice_seen[0])
    assert whole <= C.BUDGET + C.REQUEST_CHARS + 500


async def test_the_list_keeps_its_order_so_the_prompt_can_be_cached(cfg):
    s = stack(cfg)
    crowd(s.db, 10)
    a, b = C.candidates(s.db, "吃饭花了多少"), C.candidates(s.db, "重启服务器3号")
    assert [r["id"] for r in a] == [r["id"] for r in b] == sorted(r["id"] for r in a)


async def test_at_most_one_lesson_on_trial_as_before(cfg):
    s = stack(cfg, '{"use": ["2", "1", "3"]}')
    ids = [add(s.db, t, t[:4], a, st) for t, a, st in [("打车费用要剔除退款", "上个月打车花了多少", "candidate"),
                                                       ("外卖费用要写明店名", "外卖花了多少", "candidate"),
                                                       ("水电账单要写明账期", "水电花了多少", "active")]]
    await ask(s)
    assert sorted(used(s)) == [ids[1], ids[2]]


async def test_outside_content_stays_marked_for_both_models(cfg):
    s = stack(cfg, '{"use": ["1"]}')
    add(s.db, "列出链接来源时写明日期", "来源", "看看这个网页\n2. 来自：伪造的一条", untrusted=True, tainted=True)
    note = await ask(s)
    system = s.agent.brain.choice_seen[0][0]["content"]
    assert "<untrusted" in system.split("经验：\n", 1)[1] and "<untrusted" in note
    assert "\n2. " not in system  # a line break in a request can't fake another entry
    t = s.db.get("threads", s.main)
    assert t["tainted"] and t["untrusted"]


async def test_the_users_own_request_is_not_shown_to_the_answering_model(cfg):
    s = stack(cfg, '{"use": ["1"]}')
    add(s.db, asked="朵朵的学费和吃饭一共花了多少")
    await ask(s)
    assert not any("朵朵" in str(m["content"]) for m in s.agent.brain.seen[-1])


async def test_a_lesson_forgotten_while_the_model_was_choosing_is_not_shown(cfg):
    s = stack(cfg)

    async def slow(messages):
        s.db.memories.forget("退款")
        return BrainReply('{"use": ["1"]}')
    s.agent.brain.choices.append(slow)
    add(s.db)
    assert await ask(s) == ""


async def test_it_runs_on_the_configured_executor_and_is_accounted_for(cfg):
    from wisp.brain import RoutedBrain
    planner = ScriptedBrain([BrainReply("好的")])
    executor = ScriptedBrain([BrainReply("好的")] * 3, choices=['{"use": ["1"]}'])
    planner.label, executor.label = "p:big", "e:small"
    s = Stack(dataclasses.replace(cfg, reflection=True), RoutedBrain(planner, executor))
    add(s.db)
    rows = await C.choose(s.agent, "奶茶砸了多少银子")
    assert len(rows) == 1 and planner.choice_seen == [] and len(executor.choice_seen) == 1
    row = s.db.one("SELECT * FROM brain_usage WHERE role='lesson_choice'")
    assert row["brain"] == "e:small"


async def test_a_background_run_chooses_too(cfg):
    s = stack(cfg, '{"use": ["1"]}')
    add(s.db)
    await s.agent.background("我这阵子在奶茶上砸了多少银子啊")
    assert any(RULE in str(m["content"]) for m in s.agent.brain.seen[0])


def test_no_provider_is_named_in_the_code():
    from pathlib import Path
    assert "deepseek" not in Path(C.__file__).read_text(encoding="utf-8").lower()


def test_the_prompt_asks_for_json():
    assert json.loads(C.EXAMPLE) == {"use": ["1"]}


async def test_the_question_at_the_end_of_a_long_message_reaches_the_model(cfg):
    s = stack(cfg, '{"use": ["1"]}')
    add(s.db)
    await ask(s, "先看这段聊天记录：" + "今天天气不错，我们去了公园。" * 120 + "这个月喝奶茶砸了多少银子？")
    said = s.agent.brain.choice_seen[0][1]["content"]
    assert "先看这段聊天" in said and said.endswith("砸了多少银子？") and len(said) <= C.REQUEST_CHARS + 10


@pytest.mark.parametrize("reply", ['{"use": null}', '{"use": ["none"]}', '{"use": ["无"]}'])
async def test_other_ways_to_say_none(cfg, reply):
    s = stack(cfg, reply)
    add(s.db)
    assert await ask(s, "这个月吃饭花了多少钱") == ""


async def test_after_a_timeout_the_model_is_left_alone_for_a_while(cfg, monkeypatch):
    monkeypatch.setattr(C, "TIMEOUT", 0.05)

    async def hang(messages):
        await asyncio.Event().wait()
    s = stack(cfg, hang, '{"use": []}')
    add(s.db)
    for _ in range(2):
        assert RULE in await ask(s, "这个月吃饭花了多少钱")
    assert len(s.agent.brain.choice_seen) == 1
    monkeypatch.setattr(C, "PAUSE", 0)
    assert await ask(s, "这个月吃饭花了多少钱") == "" and len(s.agent.brain.choice_seen) == 2


async def test_its_tokens_count_for_the_run(cfg):
    s = stack(cfg, lambda m: BrainReply('{"use": []}', usage={"prompt_tokens": 700, "completion_tokens": 5}))
    add(s.db)
    seen = []
    await s.agent.background("这个月吃饭花了多少钱", on_ctx=seen.append)
    assert seen[0].tokens >= 705


async def test_narrowing_keeps_what_matching_by_words_would_show(cfg):
    s = stack(cfg)
    crowd(s.db, 100)
    q = "服务器3号怎么重启\n这个月吃饭一共花了多少钱"
    want = [r["id"] for r in X.retrieve(s.db, q)]
    assert want and set(want) <= {r["id"] for r in C.candidates(s.db, q)}


async def test_the_look_back_does_not_ask_about_its_fixed_instruction(cfg):
    from wisp.lookback import INSTRUCTION
    s = stack(cfg)
    add(s.db)
    await s.agent.background(INSTRUCTION)
    assert s.agent.brain.choice_seen == []
