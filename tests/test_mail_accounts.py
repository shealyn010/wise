"""Multi-mailbox migration, API and independent sync. No real login credentials or networking."""
import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from conftest import Stack
from test_mailsync import FakeSource
from wisp import connectors as C
from wisp.app import create_app
from wisp.channels.storage import PrivateStore
from wisp.mailservice import MailService
from wisp.mailsync import ImapSource, MailSync
from wisp.tools import build_tools, h_mail_list


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def no_network(self):
        raise AssertionError("network disabled in multi-mailbox tests")
    monkeypatch.setattr(ImapSource, "_connect", no_network)


class Source(FakeSource):
    def __init__(self):
        super().__init__()
        self.closed, self.tested = False, False

    def close(self):
        self.closed = True

    def test(self):
        self.tested = True


def account(aid, email, **kwargs):
    return {"id": aid, "email": email, "preset": "qq", "password": "", "label": "",
            "notify": True, "triage": False, **kwargs}


def test_migration_preserves_cursor_and_mutes_and_is_idempotent(cfg):
    store = PrivateStore(cfg.data_dir, "mail")
    legacy = {"preset": "qq", "email": "me@qq.com", "password": "", "notify": False}
    cursor = {"last_uid": 42, "uidvalidity": 9}
    rules = [{"id": 1, "field": "sender", "value": "promo@"}]
    store.data = {"account": legacy, "sync": cursor, "mutes": rules}
    store.save()
    stack = Stack(cfg)
    service = MailService(cfg, stack.agent)
    migrated = service.account
    assert migrated["id"] and migrated["email"] == legacy["email"]
    assert migrated["password"] == "" and migrated["notify"] is False
    assert service.store.data["sync"] == {migrated["id"]: cursor}
    assert service.mutes() == rules and "account" not in service.store.data
    assert "password" not in service.public() and service.public()["last_uid"] == 42
    reloaded = MailService(cfg, stack.agent)
    assert reloaded.store.data == service.store.data


async def test_migrated_toggle_preserves_sync_state(cfg):
    store = PrivateStore(cfg.data_dir, "mail")
    store.data = {"account": {"preset": "qq", "email": "me@qq.com", "password": ""},
                  "sync": {"last_uid": 42, "uidvalidity": 9}}
    store.save()
    service = MailService(cfg, Stack(cfg).agent)
    aid = service.account["id"]
    result = await service.save_account({"notify": False, "label": "工作"}, aid)
    assert result["last_uid"] == 42 and result["label"] == "工作" and not result["notify"]
    assert service.store.data["sync"][aid] == {"last_uid": 42, "uidvalidity": 9}


async def test_two_mailboxes_sync_independently_and_one_stays_silent(cfg, monkeypatch):
    stack = Stack(cfg)
    service = MailService(cfg, stack.agent)
    service.store.data["accounts"] = [account("a", "work@qq.com", label="工作"),
                                      account("b", "personal@qq.com", notify=False)]
    sources = {key: Source() for key in ("a", "b")}
    for src in sources.values():
        src.add(1, "old")
    monkeypatch.setattr(service, "source", lambda a: sources[a["id"]])
    await service.start()
    try:
        await stack.wait_for(lambda: all(service.public(a)["last_uid"] == 1 for a in service.accounts))
        assert not [e for e in stack.bus.history if e["type"] == "mail_notify"]
        for src in sources.values():
            src.add(2, "new")
        await asyncio.gather(*(sync.sync_once() for sync in service.syncs.values()))
        rows = stack.db.all("SELECT account, uid FROM mail WHERE source='imap'")
        assert {(r["account"], r["uid"]) for r in rows} == {
            ("work@qq.com", 1), ("work@qq.com", 2), ("personal@qq.com", 1), ("personal@qq.com", 2)}
        assert service.store.data["sync"] == {
            "a": {"last_uid": 2, "uidvalidity": 1}, "b": {"last_uid": 2, "uidvalidity": 1}}
        events = [e for e in stack.bus.history if e["type"] == "mail_notify"]
        assert len(events) == 1 and events[0]["account"] == "work@qq.com" and events[0]["label"] == "工作"
        assert stack.db.one("SELECT COUNT(*) n FROM domain_events")["n"] == 2
        assert not stack.db.one("SELECT id FROM brain_usage")  # triage flags are per mailbox too
        assert len(C.mail_list(stack.db)) == 4
        filtered = C.mail_list(stack.db, account="personal@qq.com")
        assert len(filtered) == 2 and all(m["account"] == "personal@qq.com" for m in filtered)
        assert C.mail_list(stack.db, account="' OR 1=1 --") == []
        assert C.mail_read(stack.db, filtered[0]["id"])["account"] == "personal@qq.com"

        # Shared mutes suppress the remaining mailbox without stopping either sync/event path.
        service.add_mute("subject", "quiet")
        sources["a"].add(3, "quiet")
        await service.syncs["a"].sync_once()
        assert len([e for e in stack.bus.history if e["type"] == "mail_notify"]) == 1
        other = service.syncs["a"]
        await service.delete_account("b")
        assert sources["b"].closed and "b" not in service.syncs
        assert "b" not in service.store.data["sync"]
        assert service.syncs["a"] is other and not other.task.done() and not sources["a"].closed
        assert len(C.mail_list(stack.db, account="personal@qq.com")) == 2
    finally:
        await service.stop()
    assert sources["a"].closed and not service.syncs and not service.log_handles


async def test_update_restarts_only_selected_mailbox(cfg, monkeypatch):
    stack = Stack(cfg)
    service = MailService(cfg, stack.agent)
    service.store.data["accounts"] = [account("a", "a@qq.com"), account("b", "b@qq.com")]
    made = []

    def source(a):
        src = Source()
        made.append(src)
        return src

    monkeypatch.setattr(service, "source", source)
    await service.start()
    try:
        await stack.wait_for(lambda: len(service.store.data.get("sync", {})) == 2)
        other = service.syncs["b"]
        await service.save_account({"notify": False}, "a")
        assert made[0].closed and not made[1].closed and len(made) == 3
        assert service.syncs["b"] is other
    finally:
        await service.stop()


def test_accounts_api_crud_compatibility_and_no_passwords(cfg):
    app = create_app(cfg)
    with TestClient(app, headers={"X-Wisp": "1"}) as c:
        assert c.get("/api/mail/accounts").json() == []
        first = c.post("/api/mail/accounts", json={"email": "work@qq.com", "label": "工作", "password": ""}).json()
        second = c.post("/api/mail/accounts", json={"preset": "gmail", "email": "home@gmail.com", "password": ""}).json()
        assert first["id"] != second["id"] and first["label"] == "工作"
        assert "password" not in first and "password" not in second
        assert "password" not in c.get("/api/mail/accounts").text
        assert c.get("/api/mail/account").json()["id"] == first["id"]
        changed = c.put(f"/api/mail/accounts/{second['id']}", json={"notify": False}).json()
        assert changed["notify"] is False and "password" not in changed
        assert c.get("/api/mail/accounts").json()[0]["notify"] is True
        assert c.put("/api/mail/account", json={"label": "first"}).json()["id"] == first["id"]
        assert c.delete("/api/mail/account").json()["id"] == second["id"]
        assert c.delete(f"/api/mail/accounts/{second['id']}").json() == {"ok": True}
        assert c.get("/api/mail/accounts").json() == []
        assert c.delete(f"/api/mail/accounts/{second['id']}").status_code == 404
        assert c.put("/api/mail/accounts/missing", json={"notify": False}).status_code == 404
        assert c.post("/api/mail/accounts/missing/test").status_code == 404
        assert "password" not in c.get("/api/mail/account").json()
        persisted = json.loads((cfg.data_dir / "channels" / "mail.json").read_text(encoding="utf-8"))
        assert persisted["accounts"] == [] and "account" not in persisted


def test_account_api_validation_and_x_wisp(cfg):
    app = create_app(cfg)
    with TestClient(app, headers={"X-Wisp": "1"}) as c:
        for payload in ({}, {"email": "invalid"}, {"email": "a@qq.com", "label": []},
                        {"email": "a@qq.com", "preset": []}, {"email": "a@qq.com", "notify": 1},
                        {"email": "a@qq.com", "poll_seconds": True}):
            assert c.post("/api/mail/accounts", json=payload).status_code == 400
        first = c.post("/api/mail/accounts", json={"email": "a@qq.com"}).json()
        assert c.post("/api/mail/accounts", json={"email": "A@qq.com"}).status_code == 409
        assert c.post(f"/api/mail/accounts/{first['id']}/test").status_code == 409
        for method, url, payload in (
            ("POST", "/api/mail/accounts", {"email": "b@qq.com"}),
            ("PUT", f"/api/mail/accounts/{first['id']}", {"notify": False}),
            ("DELETE", f"/api/mail/accounts/{first['id']}", None),
            ("POST", f"/api/mail/accounts/{first['id']}/test", None),
        ):
            assert c.request(method, url, json=payload, headers={"X-Wisp": ""}).status_code == 403


def test_login_test_targets_requested_account_and_sanitizes_errors(cfg, monkeypatch):
    app = create_app(cfg)
    service = app.state.mail
    service.store.data["accounts"] = [account("a", "a@qq.com"), account("b", "b@qq.com")]
    seen = []

    def source(a):
        seen.append(a["id"])
        return Source()

    with TestClient(app, headers={"X-Wisp": "1"}) as c:
        monkeypatch.setattr(service, "source", source)
        assert c.post("/api/mail/accounts/b/test").json() == {"ok": True, "idle": False}
        assert seen == ["b"]

        class Broken(Source):
            def test(self):
                raise RuntimeError("untrusted server text must be hidden")

        monkeypatch.setattr(service, "source", lambda a: Broken())
        r = c.post("/api/mail/accounts/a/test")
        assert r.status_code == 400 and "RuntimeError" in r.text and "untrusted server text" not in r.text


async def test_account_filter_reaches_agent_tool(cfg):
    stack = Stack(cfg)
    for address in ("a@qq.com", "b@qq.com"):
        mid = C.mail_receive(stack.db, "person@example.com", address, "body")
        stack.db.update("mail", mid, source="imap", account=address, uid=1)
    tool = build_tools()["mail_list"]
    assert "account" in tool.parameters["properties"] and tool.reads_user_data and tool.untrusted
    text = await h_mail_list(stack, {"account": "b@qq.com"})
    assert "b@qq.com" in text and "a@qq.com" not in text


async def test_new_login_or_server_does_not_reuse_saved_credential(cfg):
    service = MailService(cfg, Stack(cfg).agent)
    # A presence marker exercises removal without supplying an app password.
    service.store.data["accounts"] = [account("a", "a@qq.com", password=None)]
    service.store.data["sync"] = {"a": {"last_uid": 17, "uidvalidity": 1}}
    await service.save_account({"email": "other@qq.com"}, "a")
    assert "password" not in service.account and "a" not in service.store.data["sync"]


async def test_existing_rows_advance_restored_cursor(cfg):
    from test_mailsync import Store
    stack, src, store = Stack(cfg), Source(), Store()
    src.add(7, "already stored")
    sync = MailSync(stack.db, store, src, "a@qq.com", account_id="a")
    await sync.sync_once()
    store.data["sync"].clear()
    await sync.sync_once()
    assert store.data["sync"]["a"]["last_uid"] == 7
    assert len(C.mail_list(stack.db, account="a@qq.com")) == 1
