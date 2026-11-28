"""Mailbox binding API and the agent's mute tools."""
from fastapi.testclient import TestClient
import pytest

from conftest import ScriptedBrain, Stack, calls
from wisp.app import create_app
from wisp.brain import BrainReply
from wisp.mailservice import MailService
from wisp.mailsync import ImapSource


@pytest.fixture(autouse=True)
def offline_imap(monkeypatch):
    def no_network(self):
        raise OSError("IMAP network disabled in API unit tests")
    monkeypatch.setattr(ImapSource, "_connect", no_network)


def client(cfg):
    cfg.scheduler_enabled = False  # don't start the IMAP loop in tests
    app = create_app(cfg)
    return app, TestClient(app, headers={"X-Wisp": "1"})


def test_account_password_is_write_only(cfg):
    app, c = client(cfg)
    with c:
        r = c.put("/api/mail/account", json={"preset": "qq", "email": "me@qq.com", "password": "abcdEFGHijkl"}).json()
        assert r["configured"] and "password" not in r and "abcdEFGH" not in str(c.get("/api/mail/account").json())
        assert app.state.mail.account["password"] == "abcdEFGHijkl"
        stored = (cfg.data_dir / "channels" / "mail.json").read_text(encoding="utf-8")
        assert "abcdEFGHijkl" in stored  # private store outside the agent workspace, not the secrets table
        assert not app.state.db.one("SELECT name FROM secrets")
        # The same write-only guarantee holds for the collection and per-account update paths.
        first_id = r["id"]
        second = c.post("/api/mail/accounts", json={"email": "other@qq.com"}).json()
        assert second["id"] != first_id and "password" not in second
        assert "abcdEFGHijkl" not in c.get("/api/mail/accounts").text
        updated = c.put(f"/api/mail/accounts/{first_id}", json={"notify": False}).json()
        assert updated["configured"] and "password" not in updated
        assert app.state.mail.account["password"] == "abcdEFGHijkl"
        # Changing servers requires the user to enter their own credential again.
        changed = c.put(f"/api/mail/accounts/{first_id}", json={"preset": "custom", "host": "imap.example.com"}).json()
        assert not changed["configured"] and "password" not in app.state.mail.account


def test_account_validation(cfg):
    _, c = client(cfg)
    with c:
        assert c.put("/api/mail/account", json={"preset": "hotmail"}).status_code == 400
        assert c.put("/api/mail/account", json={"email": "not-an-email"}).status_code == 400
        assert c.put("/api/mail/account", json={"preset": "custom", "email": "a@b.co", "host": "bad host!", "port": 993}).status_code == 400
        assert c.put("/api/mail/account", json={"email": "a@b.co", "password": "授权码"}).status_code == 400
        assert c.put("/api/mail/account", json={"email": "a@b.co", "poll_seconds": 5}).status_code == 400
        assert c.post("/api/mail/account/test").status_code == 409
        assert c.put("/api/mail/account", json={"email": "a@b.co"}, headers={"X-Wisp": ""}).status_code == 403


def test_mute_rules_crud(cfg):
    _, c = client(cfg)
    with c:
        r = c.post("/api/mail/mutes", json={"field": "sender", "value": "newsletter@"}).json()
        assert r == {"id": 1, "field": "sender", "value": "newsletter@"}
        assert c.post("/api/mail/mutes", json={"field": "body", "value": "x"}).status_code == 400
        assert c.post("/api/mail/mutes", json={"field": "keyword", "value": ""}).status_code == 400
        assert [m["id"] for m in c.get("/api/mail/mutes").json()] == [1]
        assert c.delete("/api/mail/mutes/1").json() == []
        assert c.delete("/api/mail/mutes/1").status_code == 404


async def test_agent_mute_tool_edits_the_same_rules(cfg):
    brain = ScriptedBrain([calls(("mail_mute", {"sender": "promo@shop.example"})), BrainReply("ok")])
    s = Stack(cfg, brain)
    svc = MailService(cfg, s.agent)
    s.db.mail_service = svc
    await s.agent.send(s.main, "以后 promo@shop.example 的邮件不用提醒我")
    await s.idle()
    assert svc.mutes() == [{"id": 1, "field": "sender", "value": "promo@shop.example"}]


async def test_agent_mute_after_outside_content_asks(cfg):
    brain = ScriptedBrain([calls(("mail_read", {"id": 5})), calls(("mail_mute", {"keyword": "security"})),
                           BrainReply("ok")])
    s = Stack(cfg, brain)
    svc = MailService(cfg, s.agent)
    s.db.mail_service = svc
    await s.agent.send(s.main, "read it and mute")
    ap = await s.pending_approval()
    assert ap["method"] == "mail_mute" and ap["options"] == ["once"]
    s.sentinel.decide(ap["id"], False)
    await s.idle()
    assert svc.mutes() == []


def test_grouped_app_password_is_joined(cfg):
    app, c = client(cfg)
    with c:
        r = c.post("/api/mail/accounts", json={"preset": "gmail", "email": "me@gmail.com",
                                               "password": "abcd efgh ijkl mnop"})
        assert r.status_code == 200 and r.json()["configured"]
        assert app.state.mail.account["password"] == "abcdefghijklmnop"
