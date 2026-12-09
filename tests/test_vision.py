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


def test_images_go_to_a_model_that_can_see_them():
    """Found 2026-12-09: with only deepseek-v4-pro configured, every image came back unsupported."""
    from wisp.brain import OpenAIBrain
    pro = OpenAIBrain("https://api.deepseek.com", "deepseek-v4-pro", "k")
    assert vision.vision_brain(pro).model == "deepseek-v4-flash" and vision.vision_brain(pro).api_key == "k"
    flash = OpenAIBrain("https://api.deepseek.com", "deepseek-v4-flash", "k")
    assert vision.vision_brain(flash) is flash
    other = OpenAIBrain("http://127.0.0.1:8080/v1", "local", "k")
    assert vision.vision_brain(other) is other


def _img(w, h):
    import io
    from PIL import Image
    out = io.BytesIO()
    Image.new("RGB", (w, h), "white").save(out, "PNG")
    return out.getvalue()


def test_tall_images_are_read_in_overlapping_pieces_and_regions_zoom():
    import io
    from PIL import Image
    assert len(vision.pieces(_img(800, 600))) == 1
    long = vision.pieces(_img(1080, 6000))  # a long phone screenshot
    sizes = [Image.open(io.BytesIO(p)).size for p in long]
    assert 4 <= len(long) <= vision.MAX_TILES and all(w == 1080 for w, _ in sizes)
    assert sum(h for _, h in sizes) > 6000  # they overlap
    huge = vision.pieces(_img(1080, 60000))
    assert len(huge) == vision.MAX_TILES
    (zoom,) = vision.pieces(_img(2000, 1000), (0, 50, 25, 100))  # bottom-left quarter of the left half
    assert Image.open(io.BytesIO(zoom)).size == (1000, 1000)  # 500x500 enlarged to be read
    import pytest
    with pytest.raises(ValueError):
        vision.pieces(_img(100, 100), (50, 50, 50, 60))


def test_a_vision_model_of_the_users_choice(monkeypatch):
    from wisp.brain import OpenAIBrain
    monkeypatch.setenv("WISP_VISION_MODEL", "qwen-vl-max")
    monkeypatch.setenv("WISP_VISION_BASE_URL", "https://dashscope.example/v1")
    monkeypatch.setenv("WISP_VISION_API_KEY", "vk")
    b = vision.vision_brain(OpenAIBrain("https://api.deepseek.com", "deepseek-v4-pro", "k"))
    assert (b.model, b.base_url, b.api_key) == ("qwen-vl-max", "https://dashscope.example/v1", "vk")


async def test_look_asks_each_piece_and_ocr_uses_the_transcribe_prompt():
    from wisp.brain import BrainReply
    seen = []

    class Fake:
        async def complete(self, messages, tools):
            seen.append(messages)
            return BrainReply(content=f"part{len(seen)}", usage={"prompt_tokens": 10, "completion_tokens": 2})
    answer, usage = await vision.look(Fake(), _img(1080, 4000), "", ocr=True)
    assert len(seen) >= 2 and all(m[0]["content"] == vision.OCR_PROMPT for m in seen)
    assert "--- piece 1/" in answer and usage["prompt_tokens"] == 10 * len(seen)
    assert "Piece 1 of" in seen[0][1]["content"][0]["text"]
