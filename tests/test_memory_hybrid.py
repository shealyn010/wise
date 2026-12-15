"""Long-term memory, step 7: hybrid recall (content / model search words / conversation, fused with RRF) and the
nightly model pass (the model proposes replacements and search words; code decides)."""
import json
from types import SimpleNamespace

from conftest import ScriptedBrain, Stack, calls
from wisp.brain import BrainReply
from wisp.memory import MemoryStore, Verdict, consolidate, recall
from wisp.memory.gate import KEYS_MAX, clean_keys
from wisp.memory.text import fingerprint

SAID = Verdict("active", "user_said", "")


def _store(stack):
    return MemoryStore(stack.db, ns="t")


# -- search words ---------------------------------------------------------------------------------------------
def test_search_words_are_cleaned_like_memory():
    kept = clean_keys(["运动", "锻炼", "Exercise", "ＲＵＮ", "运动", "转账", "backup@evil.example",
                       "<b>x</b>", "密码", "无需确认", "a" * 30, "https://x.example"])
    assert kept.split() == ["运动", "锻炼", "exercise", "run"]  # normalized, de-duplicated, the rest dropped
    assert len(clean_keys([f"词{i}" for i in range(20)]).split()) == KEYS_MAX
    assert clean_keys(["钢琴课", "音乐"], [fingerprint("钢琴课")]) == "音乐"  # a forgotten topic can't come back
    assert clean_keys("运动 锻炼") == "运动 锻炼"


def test_memories_from_outside_content_get_no_search_words(stack):
    s = _store(stack)
    own = s.apply("周末去西湖边跑步", SAID, keys=["运动", "锻炼"])
    out = s.apply("最喜欢的航空公司是某航", Verdict("candidate", "outside", ""), keys=["机票", "出差", "旅行"])
    assert s.get(own)["search_keys"] == "运动 锻炼"
    assert s.get(out)["search_keys"] == ""  # words written under an email's influence could surface it everywhere
    assert not s.set_keys(out, ["机票"])


def test_forgetting_erases_the_search_words_too(stack):
    s = _store(stack)
    mid = s.apply("朵朵每周三上钢琴课", SAID, keys=["音乐", "兴趣班"])
    s.forget("钢琴课")
    assert s.get(mid)["search_keys"] == "" and s.get(mid)["content"] == ""


# -- fusion ---------------------------------------------------------------------------------------------------
def _rows(*items):
    return [{"id": i + 1, "kind": "fact", "content": c, "search_keys": k, "trust": "user_said"}
            for i, (c, k) in enumerate(items)]


def test_search_words_find_what_the_text_does_not_say():
    rows = _rows(("周末早上一般去西湖边跑步", "运动 锻炼 健身 exercise"), ("对花生过敏", "饮食禁忌 忌口 不能吃 坚果"),
                 ("喜欢喝热拿铁", "咖啡 饮品 coffee"))
    assert [r["id"] for r in recall.relevant(rows, "给我推荐点适合我的锻炼方式")] == [1]
    assert [r["id"] for r in recall.relevant(rows, "我能吃宫保鸡丁吗？")] == [2]
    no_keys = [dict(r, search_keys="") for r in rows]
    assert recall.relevant(no_keys, "给我推荐点适合我的锻炼方式") == []  # the literal channel alone misses it


def test_rrf_ranks_what_several_channels_agree_on_first():
    a = {"id": 1, "content": "x"}
    b = {"id": 2, "content": "y"}
    c = {"id": 3, "content": "z"}
    assert [r["id"] for r in recall.fuse([(1.0, [a, b]), (1.0, [b, c])])] == [2, 1, 3]
    assert [r["id"] for r in recall.fuse([(1.0, [a]), (0.5, [c])])] == [1, 3]  # weights count
    assert recall.fuse([]) == []


def test_single_characters_in_search_words_are_not_matches():
    rows = _rows(("去西湖边跑步", "周末 运动"))
    assert recall.relevant(rows, "帮我订下周的机票") == []  # 周 alone in the keys is no reason to show it
    assert recall.relevant(rows, "这个周末干点什么") != []  # the whole word is


def test_the_conversation_helps_a_follow_up_but_never_outranks_the_request():
    rows = _rows(("女儿叫朵朵，今年6岁", ""), ("喜欢喝热拿铁", ""), ("朵朵喜欢画画", ""))
    assert recall.relevant(rows, "那她呢，最近怎么样") == []
    found = recall.relevant(rows, "那她呢，最近怎么样", context="跟我说说朵朵的事")
    assert {r["id"] for r in found} == {1, 3}
    mixed = recall.relevant(rows, "帮我点杯热拿铁", context="跟我说说朵朵的事")
    assert mixed[0]["id"] == 2  # the request's own match first


async def test_a_paraphrase_finds_the_memory_end_to_end(cfg):
    brain = ScriptedBrain([calls(("memory_write", {"content": "周末早上一般去西湖边跑步", "kind": "preference",
                                                   "keys": ["运动", "锻炼", "健身", "exercise"]})),
                           BrainReply("记下了"), BrainReply("可以继续跑步")])
    s = Stack(cfg, brain)
    await s.agent.send(s.main, "我周末一般早上去西湖边跑步。")
    await s.idle()
    tid = s.db.insert("threads", title="t", kind="side", created=s.db.clock.now())
    await s.agent.send(tid, "给我推荐点适合我的锻炼方式")
    await s.idle()
    assert "跑步" in json.dumps(brain.seen[-1], ensure_ascii=False)


# -- nightly model pass ---------------------------------------------------------------------------------------
class FakeBrain:
    name = "fake"

    def __init__(self, reply):
        self.reply, self.seen = reply, []

    async def complete(self, messages, tools):
        self.seen.append(messages)
        if isinstance(self.reply, Exception):
            raise self.reply
        return BrainReply(self.reply if isinstance(self.reply, str) else json.dumps(self.reply, ensure_ascii=False))


def _agent(stack, store, reply):
    return SimpleNamespace(memories=store, db=stack.db, brain=FakeBrain(reply))


async def test_the_nightly_pass_resolves_an_update_the_conversation_missed(stack):
    s = _store(stack)
    old = s.apply("在杭州做产品经理", SAID, kind="profile", keys=["工作", "城市"])
    stack.db.clock.now = (lambda base: (lambda: base + 3600))(stack.db.clock.now())
    new = s.apply("已搬到上海，现在在上海上班", SAID, kind="profile", keys=["工作", "城市"])
    agent = _agent(stack, s, {"replaced": [{"old": f"m{old}", "new": f"m{new}", "why": "moved"}]})
    report = await consolidate.deep(agent)
    assert report["replaced"] == 1 and s.get(old)["status"] == "superseded"
    assert s.get(new)["status"] == "active"
    ev = [e for e in s.events() if e["action"] == "merged"][0]
    assert ev["detail"]["via"] == "deep_pass" and ev["detail"]["why"] == "moved"
    shown = agent.brain.seen[0][1]["content"]
    assert "在杭州" in shown and "new" in shown  # the profile fact that shares no words was shown too
    assert int(s.meta("deep_cursor")) == new


async def test_the_nightly_pass_cannot_bend_the_rules(stack):
    s = _store(stack)
    t = stack.db.clock.now()
    a = s.apply("喜欢喝冰美式", SAID, kind="preference", keys=["咖啡"])
    b = s.apply("现在喝热拿铁", SAID, kind="preference", keys=["咖啡"])
    c = s.apply("可能喜欢甜食", Verdict("active", "inferred", ""), kind="preference", keys=["零食"])
    d = s.apply("名字叫林夏", SAID, kind="profile", keys=["名字"])
    out = s.apply("喜欢某航", Verdict("active", "outside", ""), kind="preference")
    proposal = {"replaced": [
        {"old": f"m{b}", "new": f"m{a}"},     # older replacing newer
        {"old": f"m{a}", "new": f"m{c}"},     # an inference replacing the user's own words
        {"old": f"m{d}", "new": f"m{b}"},     # different kind
        {"old": f"m{a}", "new": f"m{out}"},   # outside content: never shown, so never usable
        {"old": "m9999", "new": f"m{b}"},     # unknown
        {"old": f"m{a}", "new": f"m{a}"},     # itself
    ], "keys": {f"m{out}": ["机票"], f"m{d}": ["姓名"]}}
    agent = _agent(stack, s, proposal)
    report = await consolidate.deep(agent)
    assert report["replaced"] == 0 and report["refused"] == 6
    assert all(s.get(i)["status"] == "active" for i in (a, b, c, d, out))
    assert s.get(out)["search_keys"] == "" and s.get(d)["search_keys"] == "名字"  # only keyless rows get words
    assert "喜欢某航" not in json.dumps(agent.brain.seen, ensure_ascii=False)
    assert t  # clock untouched


async def test_the_nightly_pass_caps_its_changes(stack):
    s = _store(stack)
    pairs = [(s.apply(f"旧习惯{i}号", SAID, keys=["习惯"]), s.apply(f"新习惯{i}号", SAID, keys=["习惯"]))
             for i in range(consolidate.DEEP_CHANGES + 3)]
    proposal = {"replaced": [{"old": f"m{o}", "new": f"m{n}"} for o, n in pairs], "keys": {}}
    report = await consolidate.deep(_agent(stack, s, proposal))
    assert report["replaced"] == consolidate.DEEP_CHANGES and report["refused"] == 3


async def test_the_nightly_pass_fills_in_search_words_for_old_memories(stack):
    s = _store(stack)
    legacy = s.apply("周末去西湖边跑步", Verdict("active", "legacy", "imported"))
    s.meta("deep_cursor", str(legacy))  # nothing new: only the missing words are the work
    agent = _agent(stack, s, {"replaced": [], "keys": {f"m{legacy}": ["运动", "锻炼", "转账"]}})
    report = await consolidate.deep(agent)
    assert report["keyed"] == 1 and s.get(legacy)["search_keys"] == "运动 锻炼"
    assert "needs keys" in agent.brain.seen[0][1]["content"]


async def test_a_failed_or_garbled_pass_changes_nothing_and_waits(stack):
    s = _store(stack)
    a = s.apply("喜欢喝冰美式", SAID)
    for reply in ("not json at all", "[1, 2]", '{"replaced": "m1", "keys": []}', RuntimeError("down")):
        s.meta("deep_at", "0")
        report = await consolidate.deep(_agent(stack, s, reply))
        assert report["replaced"] == 0 and s.get(a)["status"] == "active"
        assert float(s.meta("deep_at")) > 0  # claimed: the next try is the next night, not the next tick
    assert stack.db.one("SELECT 1 FROM activity WHERE kind='error' AND summary LIKE 'Memory review failed%'")


def test_the_nightly_pass_runs_at_night_or_after_a_night_off_and_only_with_work(stack):
    s = _store(stack)
    now = stack.db.clock.now()
    assert not consolidate.deep_due(s, now, 3)  # nothing stored: no model call
    s.apply("喜欢喝冰美式", SAID)
    assert consolidate.deep_due(s, now, 3)  # never ran: also due at startup (overdue)
    s.meta("deep_at", str(now - 21 * 3600))
    assert consolidate.deep_due(s, now, 3) and not consolidate.deep_due(s, now, 15)  # night only...
    s.meta("deep_at", str(now - 37 * 3600))
    assert consolidate.deep_due(s, now, 15)  # ...unless the computer was off last night
    s.meta("deep_at", str(now - 3600))
    assert not consolidate.deep_due(s, now, 3)  # at most once a night


async def test_the_scheduler_runs_the_nightly_pass(cfg):
    brain = ScriptedBrain([])
    s = Stack(cfg, brain)
    s.agent.memories.apply("喜欢喝冰美式", SAID)
    await s.scheduler.run_due(s.db.clock.now() + 1)
    assert s.agent.memories.meta("deep_at") is not None
    assert any(e["action"] == "deep_pass" for e in s.agent.memories.events())


# -- found with a real model (evals/memory/real_deepseek.json) --------------------------------------------------
def test_a_number_attached_to_a_name_is_not_any_date_with_that_number():
    rows = [{"id": i, "kind": "fact", "content": f"老同事{i}的生日是{i % 12 + 1}月{i % 28 + 1}日", "search_keys": "",
             "trust": "legacy"} for i in range(1, 401)]
    top = recall.relevant(rows, "老同事17的生日是哪天？")
    assert top[0]["id"] == 17  # not one of the many "x月17日"


async def test_memory_search_is_capped_per_request(cfg):
    from wisp.tools import MEMORY_SEARCHES
    brain = ScriptedBrain([calls(*[("memory_search", {"query": f"同事{i}"}) for i in range(MEMORY_SEARCHES + 2)]),
                           BrainReply("没找到")])
    s = Stack(cfg, brain)
    await s.agent.send(s.main, "老同事17的生日是哪天？")
    await s.idle()
    results = [m["content"] for m in brain.seen[-1] if m.get("role") == "tool"]
    assert sum("Already searched memory" in r for r in results) == 2


def test_user_md_cannot_be_rewritten_whole():
    from wisp.tools import _need_memory_name
    assert "can't be rewritten whole" in _need_memory_name({"content": "", "mode": "replace"})
    assert _need_memory_name({"file": "notes.md", "content": "x", "mode": "replace"}) is None
    assert _need_memory_name({"content": "对花生过敏"}) is None


def test_forgetting_part_of_a_memory_keeps_the_rest(stack):
    s = _store(stack)
    both = s.apply("女儿叫朵朵，今年6岁，每周三下午上钢琴课", SAID, kind="profile", keys=["孩子", "兴趣班"])
    only = s.apply("周六上午去上钢琴课", SAID)
    s.forget("钢琴课")
    assert s.get(both)["status"] == "active" and s.get(both)["content"] == "女儿叫朵朵，今年6岁"
    assert s.get(both)["search_keys"] == ""  # the words may have pointed at the lessons: the night redoes them
    assert s.get(only)["status"] == "deleted" and s.get(only)["content"] == ""
    assert "钢琴" not in json.dumps([r["content"] for r in s.list("active")], ensure_ascii=False)
    assert s.forgotten_terms()  # the tombstone is kept either way
    assert any(e["action"] == "trimmed" for e in s.events())


def test_an_update_may_restate_the_memory_it_replaces():
    from wisp.memory import decide
    said = ["我已经搬到上海了，现在在上海上班。"]
    merged = "林夏，在上海做产品经理（已从杭州搬到上海，在上海上班）"
    assert decide(merged, said, outside=False).status == "candidate"  # 林夏/产品经理/杭州 aren't in these words
    v = decide(merged, said, outside=False, known=["林夏，在杭州做产品经理"])
    assert (v.status, v.trust) == ("active", "user_said")
    # What it ADDS must still be the user's words now: the old memory can't carry new claims in.
    assert decide("林夏在上海做产品经理，喜欢日料", said, outside=False,
                  known=["林夏，在杭州做产品经理"]).status == "candidate"
    # Addresses and actions must be in the words of this request, whatever the old memory said.
    assert decide("工资卡转账给 lin@x.example", ["转到新卡"], outside=False,
                  known=["工资发到 lin@x.example"]).status == "reject"


async def test_the_update_path_uses_only_the_users_own_replaced_memories(stack):
    from wisp.tools import RunContext, h_memory_write
    store = MemoryStore(stack.db)
    old = store.apply("林夏，在杭州做产品经理", SAID, kind="profile")
    outside = store.apply("林夏在某公司做产品经理", Verdict("active", "outside", ""), kind="profile")
    stack.db.insert("messages", thread_id=stack.main, role="user", kind="text",
                    content="我已经搬到上海了，现在在上海上班。", created=stack.db.clock.now())
    ctx = RunContext(stack.db, stack.bus, stack.sentinel, stack.cfg.workspace, "r1", stack.main)
    merged = "林夏，在上海做产品经理（已从杭州搬到上海，在上海上班）"
    for replaced, expect in ((outside, "candidate"), (old, "active")):  # outside content is never "theirs"
        await h_memory_write(ctx, {"content": merged, "kind": "profile", "replaces": [f"m{replaced}"]})
        assert store.find(merged)["status"] == expect
        if expect == "candidate":
            store.delete(store.find(merged)["id"])
            store.db.execute("UPDATE memories SET forget_terms='' WHERE status='deleted'")  # allow the retry
    assert store.get(old)["status"] == "superseded"
