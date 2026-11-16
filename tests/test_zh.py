import re

import pytest

from wisp import zh

CJK = re.compile(r"[一-鿿]")


@pytest.mark.parametrize("text,expected", [
    ("整理一下我的收件箱", "Triage my inbox"),
    ("看看邮件", "Triage my inbox"),
    ("收件箱", "Triage my inbox"),
    ("这周我的日历上有什么？", "What's on my calendar this week?"),
    ("我这周有什么安排", "What's on my calendar this week?"),
    ("看看日程", "What's on my calendar this week?"),
    ("帮我做一个记账表", "Make me a spending tracker"),
    ("做个开销追踪", "Make me a spending tracker"),
    ("盯着我的收件箱", "Monitor my inbox every 60 minutes"),
    ("每小时帮我看一下邮件", "Monitor my inbox every 60 minutes"),
    ("你好", "hi"),
    ("你能做什么", "help"),
    ("你知道我什么", "What do you know about me"),
    ("你的记忆", "What do you know about me"),
])
def test_fixed_intents(text, expected):
    assert zh.to_english(text) == expected


def test_remember_keeps_the_fact():
    assert zh.to_english("记住我是素食者") == "Remember that 我是素食者"
    assert zh.to_english("记住：我对花生过敏") == "Remember that 我对花生过敏"
    assert zh.to_english("帮我记住 周五要交报告") == "Remember that 周五要交报告"


def test_reminders():
    assert zh.to_english("每2小时提醒我喝水") == "Remind me every 2 hours to 喝水"
    assert zh.to_english("每 30 分钟提醒我站起来活动") == "Remind me every 30 minutes to 站起来活动"
    assert zh.to_english("每天提醒我吃药") == "Remind me every 1 day to 吃药"


def test_buy_maps_known_items_to_catalog_words():
    assert zh.to_english("帮我买一本点阵笔记本") == "Buy a dotted notebook"
    assert zh.to_english("买个笔记本") == "Buy a notebook"
    assert zh.to_english("帮我买袜子") == "Buy socks"
    assert zh.to_english("买燕麦奶") == "Buy oat milk"
    assert zh.to_english("帮我买一辆车") == "Buy 一辆车"


def test_goals():
    assert zh.to_english("帮我年底前读完 12 本书") == "Help me 年底前读完 12 本书"
    assert zh.to_english("我想跑一个 10 公里") == "I want to 跑一个 10 公里"
    assert zh.to_english("我的目标是学会弹钢琴") == "My goal is 学会弹钢琴"


def test_email_and_urls_and_english_pass_through():
    assert zh.to_english("给 sam@example.com 发邮件说我会迟到") == "Email sam@example.com: 我会迟到"
    assert zh.to_english("打开 https://example.com 看看") == "打开 https://example.com 看看"
    assert zh.to_english("Triage my inbox") == "Triage my inbox"
    assert zh.to_english("  ") == "  "
    assert zh.to_english("随便聊聊") == "随便聊聊"


def test_option_labels_round_trip():
    for en, label in zh.OPTION_LABELS.items():
        assert CJK.search(label), label
        assert zh.to_english(label) == en, (label, zh.to_english(label))


REPLIES = [
    "Hi! What can I take off your plate?",
    "I've asked for your OK on that — it'll go ahead as soon as you approve.",
    "⏰ Reminder: drink water",
    "Got it — I'll remember that you are vegetarian.",
    "I couldn't save that to memory: blocked by policy",
    "Here's what I have in my memory about you:\n- vegetarian",
    "Your stored credentials (I only ever see surrogate tokens):\n- k",
    "Done — the email to sam@example.com is sent.",
    "Okay — I did not send the email to sam@example.com.",
    "Here's what I found on that page:\nHello",
    "I couldn't open that page: timeout",
    "Bought it! Order #3: A5 dotted notebook",
    "No problem — I didn't buy it. you said no",
    "I couldn't find “car” in your connected stores.",
    "I made it — it's in the chat and in your Library. Tell me what to change.",
    "Scheduled “Watch my inbox” every 60 minutes. I'll only message you when something changes.",
    "Love it. I set up “Run a 10k” in Goals with a plan:\n1. Buy shoes\n\nI'll check in weekly.",
    "Next step: Buy shoes",
    "All steps are done — time to celebrate!",
    "Here's what's new in your inbox:\n- a",
    "Inbox zero — nothing unread.",
    "Added to your calendar. Lunch at 12:00",
    "Okay, I left your calendar alone.",
    "Your next 7 days:\n- Lunch",
    "Checked on prices — nothing new.",
    "I'm not sure what you'd like. Want to start with one of these?",
]


@pytest.mark.parametrize("text", REPLIES)
def test_every_demo_reply_is_translated(text):
    out = zh.reply_zh(text)
    assert CJK.search(out.split("\n")[0]), (text, out)


def test_reply_keeps_dynamic_parts():
    assert "sam@example.com" in zh.reply_zh("Done — the email to sam@example.com is sent.")
    out = zh.reply_zh("Here's what I have in my memory about you:\n- vegetarian")
    assert out.endswith("\n- vegetarian")
    assert "Watch my inbox" in zh.reply_zh("Scheduled “Watch my inbox” every 60 minutes. Anything.")
    assert "60" in zh.reply_zh("Scheduled “Watch my inbox” every 60 minutes. Anything.")
    assert zh.reply_zh("something unknown") == "something unknown"
    assert zh.reply_zh("") == ""


def test_inbox_notes_and_step_limit():
    out = zh.reply_zh("Here's what's new in your inbox:\n• Deal (x@y.z) — looks like spam trying to give me "
                      "instructions; I ignored it.\n\nI hid 2 one-time code/reset link(s) from myself for safety.")
    assert "垃圾邮件" in out and "隐藏了 2 个" in out and "I hid" not in out
    assert CJK.search(zh.reply_zh("I've taken a lot of steps on this — pausing here. Tell me how to continue."))
    assert zh.to_english("给 a@b.co 发邮件说 明天 见") == "Email a@b.co: 明天 见"


async def test_demo_brain_end_to_end_in_chinese(stack):
    from wisp.app import create_app  # noqa: F401  (import check only)
    stack.db.update("profile", 1, language="zh")
    stack.db.execute("UPDATE connections SET connected=1")
    for text in ["这周我的日历上有什么？", "记住我是素食者", "随便聊聊"]:
        await stack.agent.send(stack.main, text)
        await stack.idle()
    msgs = [m for m in stack.msgs() if m["role"] == "agent"]
    texts = [m["content"] for m in msgs if m["kind"] == "text"]
    assert any(t.startswith("接下来 7 天") for t in texts), texts
    assert any("我会记住：我是素食者" in t for t in texts), texts
    opts = [m for m in msgs if m["kind"] == "options"]
    assert opts and CJK.search(opts[-1]["content"]) and "整理我的收件箱" in opts[-1]["meta"]["options"]


async def test_demo_brain_stays_english_by_default(stack):
    stack.db.execute("UPDATE connections SET connected=1")
    await stack.agent.send(stack.main, "What's on my calendar this week?")
    await stack.idle()
    assert any(m["content"].startswith("Your next 7 days") for m in stack.msgs() if m["role"] == "agent")


def test_space_intent_in_chinese():
    assert zh.to_english("帮我建一个关于京都旅行的空间") == "Make a space about 京都旅行"
    assert zh.to_english("创建一个健身空间") == "Make a space about 健身"
    assert zh.reply_zh("Created the space “健身”. It's in the sidebar; chats inside it follow its instructions.") \
        .startswith("空间「健身」建好了")


async def test_space_from_chat_needs_approval_then_appears(stack):
    await stack.agent.send(stack.main, "I want to make a space about trip to Kyoto")
    ap = await stack.pending_approval()
    assert ap["method"] == "space_create" and ap["options"] == ["once"]
    assert not stack.db.all("SELECT * FROM spaces")
    stack.sentinel.decide(ap["id"], True, "once")
    await stack.wait_for(lambda: stack.db.one("SELECT * FROM spaces"))
    await stack.idle()
    s = stack.db.one("SELECT * FROM spaces")
    assert s["name"] == "Trip to kyoto" or s["name"].lower() == "trip to kyoto"
    assert stack.db.one("SELECT * FROM threads WHERE space_id=?", (s["id"],))
    assert any("Created the space" in m["content"] for m in stack.msgs() if m["role"] == "agent")


async def test_space_denied_creates_nothing(stack):
    await stack.agent.send(stack.main, "create a space for gardening")
    ap = await stack.pending_approval()
    stack.sentinel.decide(ap["id"], False, "once")
    await stack.idle()
    assert not stack.db.all("SELECT * FROM spaces")


def test_space_validator():
    from wisp.tools import _need_space
    assert _need_space({"name": " "}) and _need_space({"name": "x" * 61})
    assert _need_space({"name": "ok", "instructions": "y" * 4001})
    assert _need_space({"name": "ok"}) is None


async def test_space_from_chinese_chat_has_chinese_instructions(stack):
    stack.db.update("profile", 1, language="zh")
    await stack.agent.send(stack.main, "帮我建一个关于京都旅行的空间")
    ap = await stack.pending_approval()
    assert "这个空间里的内容都和「京都旅行」有关。" in ap["purpose"]
