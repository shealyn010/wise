"""Finding the lesson for a request (wisp/experience.py: match). The cases with real wording come from the DeepSeek
calibration of 2026-12-25, where 28 lessons were written and none was ever found."""
import sqlite3

import pytest

from conftest import Stack
from wisp import experience as X
from wisp.db import DB

ASKED = "帮我算一下这周开会一共要花几个小时"
RULE = "统计会议时长这类汇总时，只把已确定的项目计入主数字，标题里带“暂定”的项目要单列说明。"
TRIGGER = "会议时长统计 暂定会议 待定事项 汇总求和 未确认"


@pytest.fixture
def db(cfg):
    return Stack(cfg).db


def add(db, text=RULE, trigger=TRIGGER, asked=ASKED, **kw):
    return X.add(db, text, trigger, "t", "t", False, asked=asked, **kw)


@pytest.mark.parametrize("ask", ["下周的会议加起来要多少时间？", "领导问我这周和下周开会总共要多久，给我一个数", "本周会议时长"])
def test_a_long_trigger_does_not_hide_a_lesson_from_a_short_request(db, ask):
    lid = add(db)
    assert [r["id"] for r in X.retrieve(db, ask)] == [lid]


@pytest.mark.parametrize("ask", ["帮我约一个下周二下午的会议", "把周三的会议改到周四", "会议纪要帮我整理一下", "今天天气怎么样",
                                 "把这周日历上的安排全部列给我", "讲个笑话", "", "   ", "？？", "帮我看一下", "多少"])
def test_the_same_word_or_nothing_in_common_is_not_enough(db, ask):
    add(db)
    assert X.retrieve(db, ask) == []


def test_english_requests_work_too(db):
    lid = add(db, "State the exact model of each product and flag specs that could not be verified.",
              "product comparison, exact model, unverified specs", "Compare these two laptops for me")
    assert [r["id"] for r in X.retrieve(db, "compare these two phones for me")] == [lid]
    assert X.retrieve(db, "write a birthday message for my sister") == []


def test_whatever_was_found_before_still_is(db):
    """A short trigger against a long text (the look-back passes a whole chat), and lessons from before `asked`."""
    lid = add(db, "列目标时写出下一步", "目标 列出", "")
    assert [r["id"] for r in X.retrieve(db, "昨天聊了很多，后来我让你列出目标，你给了三条，再后来我们说起周末去爬山的事")] == [lid]


def test_the_best_match_comes_first_and_at_most_k(db):
    for i, (text, asked) in enumerate([("打车费用要剔除退款", "我上个月打车花了多少钱"), ("外卖费用要剔除退款", "我上个月外卖花了多少钱"),
                                       ("超市费用要写明店名", "我上个月超市花了多少钱"), ("水电费用要写明账期", "我上个月水电花了多少钱")]):
        lid = add(db, text, text[:4], asked)
        db.update("experiences", lid, status="active")
    got = X.retrieve(db, "这个月外卖花了多少钱")
    assert got[0]["text"].startswith("外卖") and len(got) <= X.TOP_K


async def test_a_reflection_keeps_the_request_it_came_from_but_no_secret(cfg):
    from wisp.brain import BrainReply
    s = Stack(cfg)

    class Brain:
        name = "b"

        async def complete(self, messages, tools):
            return BrainReply('{"lesson": "%s", "trigger": "%s"}' % (RULE.replace('"', ""), TRIGGER))
    s.agent.brain = Brain()
    lid = await X.reflect(s.agent, ASKED, "- wrong", "msg:7", "user correction", False)
    assert s.db.get("experiences", lid)["asked"] == ASKED
    s.db.execute("DELETE FROM experiences")
    lid = await X.reflect(s.agent, "我的密码是 hunter2abc，帮我算开会时间", "- wrong", "msg:8", "user correction", False)
    assert "hunter2abc" not in s.db.get("experiences", lid)["asked"]


def test_an_old_database_gets_the_column(tmp_path, cfg):
    s = Stack(cfg)
    path = cfg.db_path
    s.db._conn.close()
    raw = sqlite3.connect(path)
    raw.execute("ALTER TABLE experiences DROP COLUMN asked")
    raw.commit()
    raw.close()
    db = DB(path, s.db.clock)
    assert add(db) and db.one("SELECT asked FROM experiences")["asked"] == ASKED
    db._conn.close()


def test_deleting_a_message_deletes_the_copy_a_lesson_kept_of_it(cfg):
    from fastapi.testclient import TestClient

    from wisp.app import create_app
    app = create_app(cfg)
    with TestClient(app, headers={"X-Wisp": "1"}) as c:
        db = app.state.db
        thread = db.main_thread_id
        mid = db.insert("messages", thread_id=thread, role="user", kind="text", content=ASKED, created=1)
        mine = add(db)
        folded = add(db, "列目标时写出下一步", "目标 列出", f"看一下待办\n{ASKED}")  # two messages answered together
        other = add(db, "回答天气要写温度和降雨", "天气 预报", "今天天气怎么样")
        assert c.delete(f"/api/messages/{mid}").status_code == 200
        kept = {r["id"]: r["asked"] for r in db.all("SELECT id, asked FROM experiences")}
        assert kept == {mine: "", folded: "", other: "今天天气怎么样"}


@pytest.mark.parametrize("secret", ["连一下 postgres://root:Hunter22@10.0.0.5/db", "用 ghp_" + "16C7e42F292c6912E7710c838347Ae178B4a 登录",
                                    "pwd: Xk92mmQ1", "Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0", "转到 6222021234567890123",
                                    "key 是 wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"])
def test_a_request_that_looks_like_it_holds_a_credential_is_not_copied(secret):
    assert X.keepable(secret) == ""
    assert X.keepable(ASKED) == ASKED and X.keepable("compare these two phones for me") and X.keepable("12 月 26 日的会议")


async def test_a_message_deleted_while_the_lesson_is_being_written_leaves_no_copy(cfg):
    from wisp.brain import BrainReply
    s = Stack(cfg)
    mid = s.db.insert("messages", thread_id=s.main, role="user", kind="text", content=ASKED, created=1)

    class Slow:
        name = "slow"

        async def complete(self, messages, tools):
            s.db.execute("DELETE FROM messages WHERE id=?", (mid,))
            X.forget_request(s.db, ASKED)
            return BrainReply('{"lesson": "统计会议时长时排除暂定的会议", "trigger": "会议 时长"}')
    s.agent.brain = Slow()
    lid = await X.reflect(s.agent, ASKED, "- wrong", "msg:9", "user correction", False)
    assert s.db.get("experiences", lid)["asked"] == ""


def test_the_api_never_shows_the_copy_and_removing_a_lesson_erases_it(cfg):
    from fastapi.testclient import TestClient

    from wisp.app import create_app
    app = create_app(cfg)
    with TestClient(app, headers={"X-Wisp": "1"}) as c:
        db = app.state.db
        lid = add(db)
        answers = [c.get("/api/experiences").json()[0], c.delete(f"/api/experiences/{lid}").json()]
        assert db.get("experiences", lid)["asked"] == ""
        answers.append(c.post(f"/api/experiences/{lid}/restore").json())
        assert all(a["id"] == lid and "asked" not in a for a in answers)


def test_a_workflow_step_is_matched_by_its_own_task_not_by_the_words_around_it(cfg):
    from wisp.tools import RunContext
    s = Stack(cfg)

    def step(task):
        wid = s.db.insert("workflows", title="w", created=0)
        s.db.insert("wf_nodes", workflow_id=wid, node_id="a", task=task)
        ctx = RunContext(s.db, s.bus, s.sentinel, cfg.workspace, "r", None)
        ctx.workflow = (wid, "a")
        return X.subject(s.db, ctx, f"You are doing one step of the workflow “w”.\n\nStep a: {task}\n\nDo only this step.")
    lid = add(s.db, "汇总发票时剔除退款", "发票汇总 退款剔除", step("汇总上个月的打车发票"))
    assert X.retrieve(s.db, step("查京都红叶的最佳时间")) == []
    assert [r["id"] for r in X.retrieve(s.db, step("汇总这个月的打车发票"))] == [lid]


def test_long_texts_are_not_kept_in_the_cache():
    from wisp import lesson_match as M
    for f in (M.topic, M.pairs, M.asks_for):
        f.cache_clear()
    assert M.fit("我们聊了很多别的事情，" * 500, ASKED, TRIGGER) == 0
    assert sum(f.cache_info().currsize for f in (M.topic, M.pairs, M.asks_for)) == 0
