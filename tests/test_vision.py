"""Looking at the screen: every screenshot needs the user's OK; what is seen counts as private + outside content."""
from conftest import Stack
from wisp import vision
from wisp.sentinel import Action

PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 16


def shot(**kw):
    return Action("screen", "capture", "read", target="screen", purpose="Take a screenshot", **kw)


async def test_screenshots_always_ask_and_never_offer_always(cfg):
    s = Stack(cfg)
    d = s.sentinel.evaluate(shot())
    assert d.verdict == "ask" and d.options == ["once", "hour"]
    ap = s.sentinel.create_approval(shot(), d, None)
    s.sentinel.decide(ap["id"], True, "hour")
    assert s.sentinel.evaluate(shot()).verdict == "allow"  # the user chose "for 1 hour"


async def test_look_at_screen_end_to_end(cfg, monkeypatch):
    monkeypatch.setattr(vision, "capture_screen", lambda: PNG)
    s = Stack(cfg)
    await s.agent.send(s.main, "帮我看看我的屏幕上是什么")
    ap = await s.pending_approval()
    assert ap["connector"] == "screen" and ap["options"] == ["once", "hour"]
    s.sentinel.decide(ap["id"], True)
    await s.idle()
    assert "屏幕上是一个打开的窗口" in s.agent_texts()[-1]
    t = s.db.get("threads", s.main)
    assert t["tainted"] == 1 and t["untrusted"] == 1  # private and possibly outside content from now on
    assert s.db.one("SELECT 1 FROM brain_usage WHERE role='vision'")


async def test_denied_or_failing_capture_says_so(cfg, monkeypatch):
    s = Stack(cfg)
    await s.agent.send(s.main, "看看我的屏幕")
    ap = await s.pending_approval()
    s.sentinel.decide(ap["id"], False)
    await s.idle()
    assert "没能看到" in s.agent_texts()[-1] or "won't" in s.agent_texts()[-1].lower()

    def broken():
        raise RuntimeError("couldn't take a screenshot (no desktop session?)")
    monkeypatch.setattr(vision, "capture_screen", broken)
    s2 = Stack(cfg)
    await s2.agent.send(s2.main, "看看我的屏幕")
    s2.sentinel.decide((await s2.pending_approval())["id"], True)
    await s2.idle()
    assert "没能看到" in s2.agent_texts()[-1]


async def test_describe_sends_the_image_to_the_executor(cfg):
    seen = {}

    class Brain:
        name = "fake"

        async def complete(self, messages, tools):
            seen["messages"], seen["tools"] = messages, tools
            from wisp.brain import BrainReply
            return BrainReply("a red square")
    answer, _ = await vision.describe(Brain(), PNG, "what colour?")
    part = seen["messages"][1]["content"][1]
    assert answer == "a red square" and seen["tools"] == [] and part["image_url"]["url"].startswith("data:image/png;base64,")
