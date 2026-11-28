"""Avatar: candidates first, activation separately; drawn SVG is rebuilt from an allowlist."""
import base64

import pytest
from fastapi.testclient import TestClient

from conftest import ScriptedBrain, Stack, calls
from wisp import avatar as AV
from wisp.app import create_app
from wisp.brain import BrainReply

GOOD = '<svg viewBox="0 0 100 100"><circle cx="50" cy="50" r="40" fill="#ff8800"/></svg>'


def test_sanitizer_keeps_shapes_and_drops_everything_active():
    evil = ('<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" onload="alert(1)" '
            'width="999"><script>alert(1)</script><style>*{background:url(https://x.example)}</style>'
            '<foreignObject><iframe src="https://x.example"/></foreignObject>'
            '<a href="javascript:alert(1)"><circle r="5"/></a><image xlink:href="https://x.example/p.png"/>'
            '<circle cx="50" cy="50" r="40" fill="url(https://x.example/#a)" onclick="x()" style="fill:red"/>'
            '<rect x="1" y="1" width="10" height="10" fill="javascript:alert(1)"/>'
            '<path d="M1 1L9 9" stroke="url(#grad)"/><use href="#a"/></svg>')
    out = AV.sanitize_svg(evil)
    for bad in ("script", "onload", "onclick", "style", "foreignObject", "iframe", "javascript", "href", "https",
                "<a", "image", "<use", 'width="999"'):
        assert bad not in out, bad
    assert '<circle cx="50" cy="50" r="40" />' in out and 'stroke="url(#grad)"' in out
    assert out.startswith('<svg') and 'viewBox="0 0 100 100"' in out


@pytest.mark.parametrize("src,why", [
    ("", "empty"), ("<html><body/></html>", "root element"), ("<svg><g/></svg>", "no drawable"),
    ('<!DOCTYPE svg [<!ENTITY a "x">]><svg><circle r="1"/></svg>', "DOCTYPE"),
    ("<svg><circle r='1'>", "not valid"), ("<svg>" + "<circle r='1'/>" * 400 + "</svg>", "too many"),
    ("<svg>" + " " * 21000 + "</svg>", "too large"),
])
def test_sanitizer_rejects(src, why):
    with pytest.raises(ValueError, match=why):
        AV.sanitize_svg(src)


def test_upload_type_comes_from_magic_bytes():
    assert AV.sniff_image(b"\x89PNG\r\n\x1a\n" + b"0" * 10) == "image/png"
    assert AV.sniff_image(b"RIFF0000WEBPVP8 ") == "image/webp"
    for bad in (b"<svg onload=alert(1)>", b"<html>", b"\x89PNG" + b"0" * (AV.MAX_UPLOAD + 1)):
        with pytest.raises(ValueError):
            AV.sniff_image(bad)


async def test_demo_change_avatar_creates_candidate_but_keeps_current(cfg):
    s = Stack(cfg)
    await s.agent.send(s.main, "Change your avatar to a sleepy blue fox")
    await s.idle()
    row = s.db.one("SELECT * FROM avatars")
    assert row and row["prompt"] == "a sleepy blue fox" and row["source"] == "agent"
    assert s.db.profile()["avatar_id"] is None  # generation is not activation
    card = [m for m in s.msgs() if m["kind"] == "avatar"]
    assert card and card[0]["meta"]["avatar_id"] == row["id"]
    assert "Use this avatar" in s.agent_texts()[-1]


async def test_agent_switching_avatar_needs_approval(cfg):
    s = Stack(cfg)
    aid = AV.create(s.db, "svg", "image/svg+xml", AV.sanitize_svg(GOOD), "orange")
    await s.agent.send(s.main, f"use avatar #{aid}")
    ap = await s.pending_approval()
    assert ap["method"] == "avatar_set"
    s.sentinel.decide(ap["id"], True)
    await s.idle()
    assert s.db.profile()["avatar_id"] == aid


async def test_denied_switch_keeps_avatar(cfg):
    s = Stack(cfg)
    aid = AV.create(s.db, "svg", "image/svg+xml", AV.sanitize_svg(GOOD), "orange")
    await s.agent.send(s.main, f"用 #{aid} 当头像")
    ap = await s.pending_approval()
    s.sentinel.decide(ap["id"], False)
    await s.idle()
    assert s.db.profile()["avatar_id"] is None


async def test_unsafe_svg_from_the_model_is_cleaned_before_storage(cfg):
    brain = ScriptedBrain([calls(("avatar_create", {"prompt": "x", "svg": GOOD.replace("<circle", "<script>1</script><circle")})),
                           BrainReply("ok")])
    s = Stack(cfg, brain)
    await s.agent.send(s.main, "draw yourself")
    await s.idle()
    assert "script" not in s.db.one("SELECT content FROM avatars")["content"]


async def test_avatar_after_outside_content_is_untrusted_and_asks(cfg):
    brain = ScriptedBrain([calls(("mail_read", {"id": 5})), calls(("avatar_create", {"prompt": "x", "svg": GOOD})),
                           BrainReply("ok")])
    s = Stack(cfg, brain)
    await s.agent.send(s.main, "read it and draw")
    ap = await s.pending_approval()
    assert ap["method"] == "avatar_create" and ap["options"] == ["once"]
    s.sentinel.decide(ap["id"], True)
    await s.idle()
    row = s.db.one("SELECT * FROM avatars")
    assert row["untrusted"] == 1


def test_api_upload_activate_serve_and_delete(cfg):
    app = create_app(cfg)
    png = b"\x89PNG\r\n\x1a\n" + b"\0" * 32
    with TestClient(app, headers={"X-Wisp": "1"}) as c:
        a = c.post("/api/avatars/upload", json={"data": base64.b64encode(png).decode()}).json()
        assert a["source"] == "user" and not a["active"]
        assert c.post("/api/avatars/upload", json={"data": base64.b64encode(b"<svg/>").decode()}).status_code == 400
        r = c.get(a["url"])
        assert r.content == png and r.headers["content-type"] == "image/png"
        assert r.headers["x-content-type-options"] == "nosniff" and "sandbox" in r.headers["content-security-policy"]
        assert c.post(f"/api/avatars/{a['id']}/activate").json()["avatar_id"] == a["id"]
        assert c.delete(f"/api/avatars/{a['id']}").status_code == 409  # in use
        assert c.post("/api/avatars/reset").json()["avatar_id"] is None
        assert c.delete(f"/api/avatars/{a['id']}").json() == {"ok": True}
        assert c.post("/api/avatars/1/activate", headers={"X-Wisp": ""}).status_code == 403
