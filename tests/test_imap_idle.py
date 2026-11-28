"""IDLE wire protocol and lifecycle, entirely offline and without login credentials."""
import asyncio
import io
import threading
from collections import deque

import pytest

from conftest import Stack
from test_mailsync import FakeSource, Store
from wisp import mailsync
from wisp.mailsync import ImapSource, MailSync, idle_exists


@pytest.mark.parametrize("line,expected", [
    (b"* 12 EXISTS\r\n", True), (b"* 0 EXISTS", True), (b"* 4 exists\n", True),
    (b"* 12 EXPUNGE\r\n", False), (b"+ idling\r\n", False),
    (b"A1 OK EXISTS\r\n", False), (b"* OK 12 EXISTS\r\n", False),
])
def test_idle_exists(line, expected):
    assert idle_exists(line) is expected


def test_body_literal_reads_across_socket_chunks():
    class Chunked(io.BytesIO):
        def read(self, size):
            return super().read(min(size, 3))

    reader = mailsync._ImapReader(Chunked(b"mail body\r\nnext line\r\n"))
    assert reader.read(9) == b"mail body"
    assert reader.readline(100) == b"\r\n"
    assert reader.readline(100) == b"next line\r\n"
    assert reader.read(5) == b""
    reader.close()


class Socket:
    def __init__(self):
        self.timeouts = []

    def makefile(self, *args, **kwargs):
        return io.BytesIO()

    def settimeout(self, value):
        self.timeouts.append(value)

    def pending(self):
        return 1

    def shutdown(self, how):
        pass


class Connection:
    def __init__(self, caps=b"IMAP4rev1 IDLE"):
        self.sock, self.file = Socket(), io.BytesIO()
        self.caps, self.lines, self.sent = caps, deque(), []
        self.tagged_commands, self.calls, self.closed = {}, [], False

    def login(self, *args):
        self.calls.append("login")

    def xatom(self, *args):
        self.calls.append("ID")

    def select(self, mailbox, readonly):
        assert mailbox == "INBOX" and readonly is True
        self.calls.append("select")
        return "OK", [b"0"]

    def capability(self):
        return "OK", [self.caps]

    def status(self, *args):
        return "OK", [b"INBOX (UIDVALIDITY 1)"]

    def uid(self, command, *args):
        if command == "search":
            return "OK", [b"1"]
        assert args == ("1", "(BODY.PEEK[])")
        return "OK", [(b"1", b"Subject: mail\r\n\r\nbody")]

    def _new_tag(self):
        self.tagged_commands[b"A1"] = None
        return b"A1"

    def send(self, data):
        self.sent.append(data)

    def readline(self):
        return self.lines.popleft()

    def shutdown(self):
        self.closed = True


def source(monkeypatch, conn):
    monkeypatch.setattr(mailsync.imaplib, "IMAP4_SSL", lambda *a, **kw: conn)
    return ImapSource("imap.example.com", 993, "", "")


def test_idle_protocol_and_connection_reuse(monkeypatch):
    conn = Connection()
    src = source(monkeypatch, conn)
    assert src.uidvalidity() == 1
    assert src.fetch_since(0, 20)[0].uid == 1
    conn.lines.extend([b"* 1 RECENT\r\n", b"+ idling\r\n", b"* 2 EXISTS\r\n", b"A1 OK done\r\n"])
    assert src.idle_wait() is True
    assert conn.sent == [b"A1 IDLE\r\n", b"DONE\r\n"]
    assert conn.calls == ["login", "ID", "select"]
    assert not conn.tagged_commands and not conn.closed
    src.close()
    assert conn.closed


def test_idle_timeout_sends_done_and_keeps_connection(monkeypatch):
    conn = Connection()
    src = source(monkeypatch, conn)
    conn.lines.extend([b"+ idling\r\n", b"A1 OK done\r\n"])
    assert src.idle_wait(timeout=0) is False
    assert conn.sent[-1] == b"DONE\r\n" and not conn.closed


def test_idle_socket_deadline_sends_done(monkeypatch):
    conn = Connection()
    src = source(monkeypatch, conn)
    conn.sock.pending = lambda: 0
    waits = []

    def wait(read, write, error, timeout):
        waits.append(timeout)
        return [], [], []

    monkeypatch.setattr(mailsync.select, "select", wait)
    conn.lines.extend([b"+ idling\r\n", b"A1 OK done\r\n"])
    assert src.idle_wait(timeout=2000) is False
    assert 0 < waits[0] <= 1500
    assert conn.sent[-1] == b"DONE\r\n" and not conn.closed


def test_without_idle_capability(monkeypatch):
    conn = Connection(b"IMAP4rev1")
    src = source(monkeypatch, conn)
    assert src.idle_wait() is False
    assert not src.supports_idle and not conn.sent


def test_stop_during_connection_does_not_proceed_to_login(monkeypatch):
    conn = Connection()
    src = ImapSource("imap.example.com", 993, "", "")

    def connecting(*args, **kwargs):
        src.close()  # stop/unbind arrived while the constructor was doing TLS
        return conn

    monkeypatch.setattr(mailsync.imaplib, "IMAP4_SSL", connecting)
    with pytest.raises(OSError, match="closed"):
        src.uidvalidity()
    assert conn.calls == [] and conn.closed and src._conn is None


@pytest.mark.parametrize("lines", [
    [b"A1 NO rejected\r\n"], [b"+ idling\r\n", b"* BYE disconnected\r\n"],
    [b"+ idling\r\n", b"* 2 EXISTS\r\n", b"A1 BAD done\r\n"],
])
def test_idle_error_discards_connection(monkeypatch, lines):
    conn = Connection()
    src = source(monkeypatch, conn)
    conn.lines.extend(lines)
    with pytest.raises(mailsync.imaplib.IMAP4.error):
        src.idle_wait()
    assert conn.closed and src._conn is None


async def test_idle_arrival_syncs_and_notifies(cfg):
    stack, seen = Stack(cfg), []

    class IdleSource(FakeSource):
        def __init__(self):
            super().__init__()
            self.waiting, self.closed = threading.Event(), threading.Event()

        def idle_wait(self, timeout):
            assert 0 < timeout <= 600
            if not self.mails:
                self.add(1, "arrived")
                return True
            self.waiting.set()
            self.closed.wait(5)
            return False

        def close(self):
            self.closed.set()

    async def notify(row):
        seen.append(row["subject"])

    src = IdleSource()
    sync = MailSync(stack.db, Store(), src, "me@example.com", notify)
    sync.start()
    try:
        await stack.wait_for(lambda: src.waiting.is_set())
        assert seen == ["arrived"] and sync.mode == "idle"
    finally:
        await asyncio.wait_for(sync.stop(), 2)
    assert src.closed.is_set() and sync.task is None


async def test_poll_fallback_and_idle_error_backoff(cfg, monkeypatch):
    stack, sleeps = Stack(cfg), []

    async def sleep(delay):
        sleeps.append(delay)
        raise asyncio.CancelledError

    monkeypatch.setattr(mailsync.asyncio, "sleep", sleep)
    poll = MailSync(stack.db, Store(), FakeSource(), "me@example.com")
    with pytest.raises(asyncio.CancelledError):
        await poll.run()
    assert poll.mode == "poll" and sleeps == [60]

    class Broken(FakeSource):
        def idle_wait(self, timeout):
            raise RuntimeError("server response must never be logged")

    with pytest.raises(asyncio.CancelledError):
        await MailSync(stack.db, Store(), Broken(), "me@example.com").run()
    assert sleeps == [60, 120]
    log = stack.db.one("SELECT * FROM activity WHERE kind='channel_error'")
    assert "RuntimeError" in str(log) and "server response" not in str(log)


async def test_repeated_idle_failures_fall_back_to_polling(cfg, monkeypatch):
    stack, sleeps = Stack(cfg), []

    async def sleep(delay):
        sleeps.append(delay)
        if len(sleeps) > mailsync.IDLE_GIVE_UP:
            raise asyncio.CancelledError

    monkeypatch.setattr(mailsync.asyncio, "sleep", sleep)

    class Broken(FakeSource):
        idles = 0

        def idle_wait(self, timeout):
            self.idles += 1
            raise RuntimeError("IDLE rejected")

    src = Broken()
    sync = MailSync(stack.db, Store(), src, "me@example.com")
    with pytest.raises(asyncio.CancelledError):
        await sync.run()
    # Three back-offs, then the account polls at its own interval instead of retrying IDLE forever.
    assert src.idles == mailsync.IDLE_GIVE_UP and sync.mode == "poll"
    assert sleeps == [120, 240, 480, 60]


async def test_idle_safety_sync_without_arrival(cfg, monkeypatch):
    stack, calls = Stack(cfg), []
    now = [1000.0]
    monkeypatch.setattr(mailsync.time, "monotonic", lambda: now[0])

    class Quiet(FakeSource):
        def fetch_since(self, last_uid, limit):
            calls.append(now[0])
            return []

        def idle_wait(self, timeout):
            if len(calls) == 2:
                raise asyncio.CancelledError
            assert timeout == 600
            now[0] += timeout
            return False

    with pytest.raises(asyncio.CancelledError):
        await MailSync(stack.db, Store(), Quiet(), "me@example.com").run()
    assert calls == [1000, 1600]
