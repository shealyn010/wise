"""Real mailbox binding: parsing, read-only sync, demo mail hidden, events only for new mail."""
from email.header import Header
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

from conftest import Stack
from wisp import connectors as C
from wisp.mailsync import MailSync, RawMail, parse_message
from wisp.tools import add_subscription, create_goal


class Store:
    def __init__(self):
        self.data, self.saved = {}, 0

    def save(self):
        self.saved += 1


class FakeSource:
    def __init__(self, validity=1):
        self.validity, self.mails = validity, []

    def add(self, uid, subject, sender="张三 <zhang@example.com>", body="hello"):
        msg = MIMEText(body, "plain", "utf-8")
        msg["Subject"] = Header(subject, "utf-8").encode()
        msg["From"] = sender
        msg["Message-ID"] = f"<m{uid}@example.com>"
        self.mails.append(RawMail(uid, msg.as_bytes()))

    def uidvalidity(self):
        return self.validity

    def fetch_since(self, last_uid, limit):
        return [m for m in self.mails if m.uid > last_uid][-limit:]


def test_parse_encoded_subject_and_sender():
    p = parse_message(b"From: =?UTF-8?B?5byg5LiJ?= <zhang@example.com>\r\nSubject: =?UTF-8?B?5Y+R56Wo5bey5byA?=\r\n"
                      b"Message-ID: <x@y>\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nbody")
    assert p.sender == "张三 <zhang@example.com>" and p.subject == "发票已开" and p.body == "body"


def test_parse_gbk_and_html_only():
    gbk = MIMEText("你好，账单", "plain", "gbk")
    gbk["Subject"] = Header("账单", "gbk").encode()
    gbk["From"] = "bank@example.com"
    assert parse_message(gbk.as_bytes()).body == "你好，账单"
    multi = MIMEMultipart("alternative")
    multi["Subject"] = "hi"
    multi["From"] = "a@b.example"
    multi.attach(MIMEText("<html><body><p>Only <b>html</b></p></body></html>", "html", "utf-8"))
    assert "Only" in parse_message(multi.as_bytes()).body and "<b>" not in parse_message(multi.as_bytes()).body


async def test_first_sync_is_silent_then_new_mail_notifies(cfg):
    s = Stack(cfg)
    src, store, seen = FakeSource(), Store(), []

    async def on_new(row):
        seen.append(row["subject"])

    src.add(1, "旧邮件一")
    src.add(2, "旧邮件二")
    sync = MailSync(s.db, store, src, "me@qq.com", on_new)
    assert len(await sync.sync_once()) == 2 and seen == []
    assert s.db.one("SELECT COUNT(*) n FROM domain_events")["n"] == 0  # old mail wakes nothing
    src.add(3, "新邮件")
    await sync.sync_once()
    assert seen == ["新邮件"] and store.data["sync"]["last_uid"] == 3
    assert s.db.one("SELECT COUNT(*) n FROM domain_events")["n"] == 1
    await sync.sync_once()  # nothing new, no duplicates
    assert s.db.one("SELECT COUNT(*) n FROM mail WHERE source='imap'")["n"] == 3


async def test_uidvalidity_change_resyncs_without_duplicates(cfg):
    s = Stack(cfg)
    src, store = FakeSource(validity=1), Store()
    src.add(5, "a")
    sync = MailSync(s.db, store, src, "me@qq.com")
    await sync.sync_once()
    src.validity = 2
    await sync.sync_once()
    assert s.db.one("SELECT COUNT(*) n FROM mail WHERE source='imap'")["n"] == 1


async def test_real_mail_hides_demo_and_wakes_subscribed_goal(cfg):
    s = Stack(cfg)
    assert C.mail_list(s.db)  # demo seed visible before binding
    demo_id = s.db.one("SELECT id FROM mail WHERE source='demo'")["id"]
    src, store = FakeSource(), Store()
    sync = MailSync(s.db, store, src, "me@qq.com")
    await sync.sync_once()  # empty first sync
    gid = create_goal(s.db, "Track invoices", ["Check invoice"])
    s.db.update("goals", gid, autopilot=1, next_wake_at=s.db.clock.now() + 86400 * 7)
    add_subscription(s.db, "goal", gid, keywords=["发票"])
    src.add(1, "发票已开具")
    await sync.sync_once()
    listed = C.mail_list(s.db)
    assert [m["subject"] for m in listed] == ["发票已开具"]
    assert C.mail_read(s.db, demo_id) is None
    assert await s.scheduler.run_due() == 1  # the real email woke the goal through the P3 path
