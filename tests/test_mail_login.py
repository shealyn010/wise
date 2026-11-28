"""Login failures are explained without server text, and a rejected password is never retried in a loop."""
import asyncio

import pytest
from fastapi.testclient import TestClient

from conftest import Stack
from test_imap_idle import Connection, source
from test_mailsync import FakeSource, Store
from wisp import mailsync
from wisp.app import create_app
from wisp.mailsync import MailAuthError, MailInboxError, MailSync, explain


def test_rejected_login_becomes_auth_error_without_server_text(monkeypatch):
    conn = Connection()

    def login(*args):
        raise mailsync.imaplib.IMAP4.error("LOGIN failed for me@qq.com secret-detail")
    conn.login = login
    src = source(monkeypatch, conn)
    with pytest.raises(MailAuthError) as e:
        src.test()
    assert "me@qq.com" not in str(e.value) and "secret" not in str(e.value)
    assert "app password" in explain(e.value) and "me@qq.com" not in explain(e.value)
    assert conn.closed and src._conn is None


def test_inbox_refused_is_its_own_reason(monkeypatch):
    conn = Connection()
    conn.select = lambda mailbox, readonly: ("NO", [b"Unsafe Login. Please contact kefu@188.com"])
    src = source(monkeypatch, conn)
    with pytest.raises(MailInboxError):
        src.uidvalidity()
    assert "IMAP access" in explain(MailInboxError("x"))
    assert "network" in explain(TimeoutError()) and "network" in explain(ConnectionRefusedError())


def test_test_reports_idle_support(monkeypatch):
    assert source(monkeypatch, Connection()).test() is True
    assert source(monkeypatch, Connection(b"IMAP4rev1")).test() is False


async def test_rejected_login_stops_sync_instead_of_retrying(cfg, monkeypatch):
    stack, sleeps = Stack(cfg), []

    async def sleep(delay):
        sleeps.append(delay)
        raise asyncio.CancelledError

    monkeypatch.setattr(mailsync.asyncio, "sleep", sleep)

    class Rejected(FakeSource):
        attempts = 0

        def uidvalidity(self):
            self.attempts += 1
            raise MailAuthError("login rejected")

    src = Rejected()
    sync = MailSync(stack.db, Store(), src, "me@example.com")
    await sync.run()  # returns on its own: no back-off loop against a wrong password
    assert src.attempts == 1 and sleeps == []
    assert sync.status == "login_failed" and "app password" in sync.error
    logs = [r["summary"] for r in stack.db.all("SELECT summary FROM activity WHERE kind='channel_error'")]
    assert logs == ["Mail login rejected; sync stopped until the app password is updated"]


async def test_status_moves_from_connecting_to_mode(cfg, monkeypatch):
    stack = Stack(cfg)

    async def sleep(delay):
        raise asyncio.CancelledError

    monkeypatch.setattr(mailsync.asyncio, "sleep", sleep)
    sync = MailSync(stack.db, Store(), FakeSource(), "me@example.com", interval=15)
    assert sync.status == "connecting" and sync.interval == 15
    with pytest.raises(asyncio.CancelledError):
        await sync.run()
    assert sync.status == "poll" and sync.error is None


def test_api_exposes_status_and_friendly_test_errors(cfg, monkeypatch):
    def rejected(self):
        raise MailAuthError("login rejected")
    monkeypatch.setattr(mailsync.ImapSource, "_connect", rejected)
    cfg.scheduler_enabled = False
    app = create_app(cfg)
    with TestClient(app, headers={"X-Wisp": "1"}) as c:
        a = c.post("/api/mail/accounts", json={"preset": "163", "email": "me@163.com", "password": "abcdEFGH",
                                              "poll_seconds": 15}).json()
        assert a["status"] in ("connecting", "login_failed") and a["poll_seconds"] == 15
        r = c.post(f"/api/mail/accounts/{a['id']}/test")
        assert r.status_code == 400 and "app password" in r.json()["detail"] and "abcdEFGH" not in r.text
        assert c.put(f"/api/mail/accounts/{a['id']}", json={"poll_seconds": 14}).status_code == 400
