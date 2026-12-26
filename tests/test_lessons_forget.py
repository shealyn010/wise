"""What the user has forgotten doesn't come back through a lesson. A lesson that names it is erased. One that only may be
about it is set aside: no model sees it again, and it can be restored through the API."""
import dataclasses

import pytest
from fastapi.testclient import TestClient

from conftest import ScriptedBrain, Stack, calls
from wisp import experience as X
from wisp import lesson_choice as C
from wisp.brain import BrainReply

TEXT = "安排朵朵的钢琴课时，先核对周三晚上是否和家长会冲突。"
ASKED = "朵朵的钢琴课帮我排一下时间"
FACT = "朵朵每周三上钢琴课"


@pytest.fixture
def s(cfg):
    return Stack(dataclasses.replace(cfg, reflection=True), ScriptedBrain([]))


def remember(db, content=FACT):
    now = db.clock.now()
    return db.insert("memories", ns=db.memories.ns, kind="fact", content=content, status="active", trust="user_said",
                     created=now, updated=now)


def add(db, text=TEXT, trigger="课程安排 时间冲突", asked=ASKED, status="active"):
    lid = X.add(db, text, trigger, "t", "t", False, asked=asked)
    db.update("experiences", lid, status=status)
    return lid


def aside(db, lid):
    r = db.get("experiences", lid)
    return r["status"] == "retired" and r["retired_reason"] == X.FORGOTTEN and r["asked"] == ""


def everything(db):
    return str(db.all("SELECT * FROM experiences")) + str(db.all("SELECT * FROM activity WHERE kind='experience'"))


async def test_the_forget_tool_reaches_lessons(s):
    remember(s.db), add(s.db)
    s.agent.brain.replies = [calls(("memory_forget", {"query": "钢琴课"})), BrainReply("好的，忘掉了"), BrainReply("好的")]
    for text in ("忘掉钢琴课的事", "朵朵的课帮我排一下时间"):
        await s.agent.send(s.main, text)
        await s.idle()
        await s.agent.wait_hooks()
    assert "家长会" not in str(s.agent.brain.seen[-1]) and "钢琴" not in everything(s.db)


@pytest.mark.parametrize("status", ["active", "candidate", "retired"])
def test_every_copy_goes_whatever_state_the_lesson_is_in(s, status):
    lid = add(s.db, status=status)
    s.db.memories.forget("钢琴课")
    assert s.db.get("experiences", lid) is None and s.db.all("SELECT * FROM experience_uses WHERE experience_id=?", (lid,)) == []


def test_it_works_without_a_matching_memory_and_with_learning_off(cfg):
    s = Stack(cfg, ScriptedBrain([]))
    add(s.db)
    assert s.db.memories.forget("钢琴课") == [] and s.db.all("SELECT * FROM experiences") == []


def test_only_the_copy_of_the_request_goes_when_the_lesson_itself_says_nothing_about_it(s):
    lid = add(s.db, "排时间前先列出已有的安排，再找空档。", "时间安排 冲突")
    s.db.memories.forget("钢琴课")
    row = s.db.get("experiences", lid)
    assert row["asked"] == "" and row["status"] == "active" and row["text"].startswith("排时间")


def test_other_lessons_stay(s):
    keep = add(s.db, "统计花费时要减去退款。", "消费 退款", "这个月花了多少")
    add(s.db)
    s.db.memories.forget("朵朵的钢琴课，游泳课")
    assert [r["id"] for r in s.db.all("SELECT id FROM experiences")] == [keep]
    s.db.memories.forget("朵朵的生日")
    assert s.db.get("experiences", keep)["asked"]


def test_what_the_forgotten_lesson_had_replaced_comes_back_unless_it_says_it_too(s):
    old, also, lid = add(s.db, "排时间前先列出已有安排。", "安排", ""), add(s.db, "钢琴课要避开周三。", "钢琴课", ""), add(s.db)
    for r in (old, also):
        X.retire(s.db, s.db.get("experiences", r), f"superseded by #{lid}", by=lid)
    s.db.memories.forget("钢琴课")
    assert [(r["id"], r["status"]) for r in s.db.all("SELECT * FROM experiences")] == [(old, "active")]


def test_deleting_a_memory_in_settings_reaches_lessons(s, cfg):
    from wisp.app import create_app
    app = create_app(dataclasses.replace(cfg, data_dir=cfg.data_dir / "app"))
    with TestClient(app, headers={"X-Wisp": "1"}) as c:
        db = app.state.db
        mid = remember(db)
        add(db)
        assert c.delete(f"/api/memories/{mid}").status_code == 200
        [row] = c.get("/api/experiences").json()
        assert aside(db, row["id"]) and C.candidates(db, ASKED) == []
        c.post(f"/api/experiences/{row['id']}/restore")  # it was about something else after all
        assert db.get("experiences", row["id"])["status"] == "active"


def test_taking_a_line_out_of_user_md_reaches_lessons(s):
    remember(s.db), remember(s.db, "住在上海")
    lid = add(s.db)
    s.db.memories.reconcile("- 住在上海\n")
    assert aside(s.db, lid)


def test_what_another_memory_still_says_is_not_forgotten(s):
    mid = remember(s.db, "朵朵学钢琴")
    remember(s.db, "朵朵每周三学钢琴，老师姓王")
    lid = add(s.db)
    s.db.memories.delete(mid)
    assert s.db.get("experiences", lid)["asked"] == ASKED


@pytest.mark.parametrize("fact", ["喜欢简短的回答", "在上海做产品经理", "Prefers window seats", "周五", ""])
def test_deleting_an_unrelated_memory_leaves_lessons_alone(s, fact):
    lid = add(s.db)
    s.db.memories.delete(remember(s.db, fact))
    assert s.db.get("experiences", lid)["asked"] == ASKED


def test_english_too(s):
    lid = add(s.db, "Check labels before suggesting snacks: no peanut products.", "snacks, allergy", "find snacks for the trip")
    other = add(s.db, "When the user asks for the total, subtract refunds.", "totals, refunds", "how much did I spend")
    s.db.memories.delete(remember(s.db, "The user is allergic to peanuts"))
    assert aside(s.db, lid) and s.db.get("experiences", other)["status"] == "active"


@pytest.mark.parametrize("when", ["before", "while reflecting"])
async def test_a_forgotten_topic_is_not_learned_again(s, when):
    async def reply(messages, tools):
        if when != "before":
            s.db.memories.forget("钢琴课")
        return BrainReply('{"lesson": "%s", "trigger": "课程安排"}' % TEXT)
    s.agent.brain.complete = reply
    if when == "before":
        s.db.memories.forget("钢琴课")
    assert await X.reflect(s.agent, ASKED, "- wrong", "t", "review", False) is None
    assert "钢琴" not in everything(s.db)


async def test_the_request_is_not_copied_when_it_names_a_forgotten_topic(s):
    async def reply(messages, tools):
        return BrainReply('{"lesson": "排时间前先列出已有的安排", "trigger": "安排"}')
    s.agent.brain.complete = reply
    s.db.memories.forget("钢琴课")
    lid = await X.reflect(s.agent, ASKED, "- wrong", "t", "review", False)
    assert s.db.get("experiences", lid)["asked"] == ""


async def test_the_activity_log_names_a_lesson_without_quoting_it(s):
    async def reply(messages, tools):
        return BrainReply('{"lesson": "%s", "trigger": "课程安排"}' % TEXT)
    s.agent.brain.complete = reply
    lid = await X.reflect(s.agent, ASKED, "- wrong", "t", "review", False)
    assert f"#{lid}" in s.db.one("SELECT summary FROM activity WHERE kind='experience' ORDER BY id DESC LIMIT 1")["summary"]
    assert TEXT not in str(s.db.all("SELECT * FROM activity"))


def test_older_log_lines_that_quote_it_go_too(s):
    add(s.db)
    s.db.log("experience", f"Learned from review: {TEXT}")
    s.db.memories.forget("钢琴课")
    assert "钢琴" not in everything(s.db)


async def test_forgetting_in_the_run_that_showed_the_lesson_does_not_break_its_score(s):
    lid = add(s.db)
    s.agent.brain.choices = ['{"use": ["1"]}']
    s.agent.brain.replies = [calls(("memory_forget", {"query": "钢琴课"})), BrainReply("好的")]
    await s.agent.send(s.main, "忘掉朵朵钢琴课的安排")
    await s.idle()
    await s.agent.wait_hooks()
    assert s.agent_texts()[-1] == "好的" and s.db.get("experiences", lid) is None
    assert s.db.all("SELECT * FROM experience_uses") == []


@pytest.mark.parametrize("query, text, erased", [
    ("朵朵的钢琴课", "安排孩子的钢琴课前，先看家长会时间。", False),  # the reflection leaves names out
    ("朵朵钢琴课", "安排孩子的钢琴课前，先看家长会时间。", False),
    ("我女儿的钢琴课", "安排钢琴课前，先看家长会时间。", False),
    ("my piano lessons", "Check school events before scheduling piano practice.", False),
    ("钢琴课", "安排孩子的钢 琴 课前，先看家长会时间。", True),
    ("钢琴课，花生", "推荐零食时排除含花生的产品。", True)])
def test_a_topic_in_other_shapes(s, query, text, erased):
    lid = add(s.db, text, "先核对", "帮我看看")
    s.db.memories.forget(query)
    assert s.db.get("experiences", lid) is None if erased else aside(s.db, lid)


@pytest.mark.parametrize("fact, text", [
    ("女儿朵朵在实验小学读二年级，每周三下午四点到五点上钢琴课，老师姓王", "安排孩子的钢琴课前，先看家长会时间。"),
    ("女儿朵朵对花生严重过敏", "推荐零食时排除含花生的产品。")])
def test_one_fact_out_of_a_long_memory_is_enough(s, fact, text):
    lid = add(s.db, text, "先核对", "帮我看看")
    s.db.memories.delete(remember(s.db, fact))
    assert aside(s.db, lid)


def test_changing_a_line_in_user_md_is_not_forgetting_what_stays_in_it(s):
    remember(s.db, "每周五开会")
    keep = [add(s.db, "用户说“这周五”时，先换算成具体日期。", "日期换算", "这周五几号"), add(s.db, "会议时长要逐条相加。", "会议统计", "开会多久")]
    s.db.memories.reconcile("- 每周四开会\n")
    assert all(s.db.get("experiences", i)["status"] == "active" for i in keep)


def test_ordinary_memories_rarely_touch_lessons_about_other_things(cfg, tmp_path):
    """The 28 lessons a real model wrote and the 16 of the first held-out set; found by the review of 2026-12-26,
    where 7 of these erased lessons for good."""
    import json
    from pathlib import Path

    from wisp.db import DB
    from wisp.memory.store import MemoryStore
    sets = [json.loads((Path("evals/lessons") / f"retrieval_{n}.json").read_text(encoding="utf-8")) for n in ("dev", "heldout")]
    facts = ["喜欢简短的回答", "住在上海", "每周五开会", "回答要用中文", "回答不要太长", "养了一只猫", "在互联网公司做产品经理", "习惯早上处理邮件",
             "邮件用英文回复", "重要邮件要马上提醒", "周末不要安排会议", "会议尽量安排在下午", "每月15号还信用卡", "女儿叫朵朵", "喜欢靠窗的座位",
             "正在找工作", "喜欢用表格对比", "每天早上七点半起床", "晚上十点后不要打扰", "用户喜欢简短的回答", "用户在准备面试", "用户希望回答直接"]
    db = DB(tmp_path / "x.db")
    db.memories = MemoryStore(db)
    for x in (x for d in sets for x in d["lessons"]):
        X.add(db, x["text"], x["trigger"], "t", "t", False, asked=x["asked"])
    stored, hidden = db.one("SELECT COUNT(*) n FROM experiences")["n"], []
    for f in facts:
        before = {r["id"] for r in X.live(db)}
        db.memories.delete(remember(db, f))
        gone = before - {r["id"] for r in X.live(db)}
        hidden.append((f, len(gone)))
        for i in gone:
            X.restore(db, db.get("experiences", i))
    assert db.one("SELECT COUNT(*) n FROM experiences")["n"] == stored > 40  # nothing is lost for good
    assert sum(n for _, n in hidden) <= 5, [h for h in hidden if h[1]]


async def test_a_memory_deleted_while_the_model_was_reflecting(s):
    mid = remember(s.db, "女儿朵朵对花生严重过敏")

    async def reply(messages, tools):
        s.db.memories.delete(mid)
        return BrainReply('{"lesson": "推荐零食时排除含花生的产品", "trigger": "零食推荐"}')
    s.agent.brain.complete = reply
    assert await X.reflect(s.agent, "推荐点零食", "- wrong", "t", "review", False) is None


def test_a_lesson_set_aside_is_not_learned_again_or_brought_back_by_itself(s):
    remember(s.db)
    old, lid = add(s.db, "钢琴课要避开周三。", "钢琴课", ""), add(s.db)
    X.retire(s.db, s.db.get("experiences", old), f"superseded by #{lid}", by=lid)
    s.db.memories.reconcile("")
    assert aside(s.db, lid) and aside(s.db, old) and X.live(s.db) == []
    assert X.add(s.db, TEXT, "课程安排 时间冲突", "t", "t", False) is None
