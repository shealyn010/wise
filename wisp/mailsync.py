"""Real mailbox binding (read-only IMAP). New mail lands in the `mail` table like any other mail, so it fires
`mail.received` events (goal/task subscriptions) and the agent's mail tools see it. Credentials come from the user
and live in the channel PrivateStore, never in the agent-visible secrets table or a prompt."""
from __future__ import annotations

import asyncio
import email
import email.header
import email.utils
import imaplib
import re
import select
import socket
import threading
import time
from dataclasses import dataclass
from typing import Protocol

from . import connectors as C

PRESETS = {
    "qq": ("imap.qq.com", 993), "163": ("imap.163.com", 993), "gmail": ("imap.gmail.com", 993),
}
BODY_CHARS = 20000
FIRST_SYNC = 20  # messages imported (silently) when an account is first bound
SAFETY_SYNC = 10 * 60
RECONNECT = 5  # seconds before reconnecting after the server dropped an idle connection
MIN_POLL = 15  # servers without IDLE (163) are polled over the kept-open connection, so this is cheap
IDLE_GIVE_UP = 3  # consecutive IDLE failures before an account falls back to polling until restarted


class MailAuthError(imaplib.IMAP4.error):
    """The server rejected the login. Retrying with the same password can get the account locked."""


class MailInboxError(imaplib.IMAP4.error):
    """Logged in, but the server refused to open INBOX (163: IMAP client access not enabled)."""


def explain(exc: BaseException) -> str:
    """A user-facing reason that never contains server text (it can echo the login)."""
    if isinstance(exc, MailAuthError):
        return "The mail server rejected the login. Turn on IMAP in your mailbox's web settings and use the app password (授权码) it generates, not your login password."
    if isinstance(exc, MailInboxError):
        return "Logged in, but the server won't open the inbox. Turn on IMAP access for third-party clients in your mailbox's web settings."
    if isinstance(exc, (socket.timeout, TimeoutError)):
        return "The mail server didn't answer in time. Check your network or proxy."
    if isinstance(exc, OSError):
        return "Couldn't reach the mail server. Check your network, proxy and the IMAP host/port."
    return f"Mail sync failed ({type(exc).__name__})."


def idle_exists(line: bytes) -> bool:
    """Only an untagged EXISTS response signals mailbox arrivals."""
    return re.fullmatch(rb"\* [0-9]+ EXISTS\r?\n?", line, re.I) is not None


class _ImapReader:
    """No read-ahead for IDLE/select, but exact-sized reads for IMAP body literals."""
    def __init__(self, raw):
        self.raw = raw

    def read(self, size):
        chunks = []
        remaining = size
        while remaining:
            chunk = self.raw.read(remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    def readline(self, size):
        return self.raw.readline(size)

    def close(self):
        self.raw.close()


@dataclass
class RawMail:
    uid: int
    data: bytes


@dataclass
class Parsed:
    sender: str
    subject: str
    body: str
    message_id: str


def _decode(value: str | None) -> str:
    if not value:
        return ""
    out = []
    for part, charset in email.header.decode_header(value):
        if isinstance(part, bytes):
            try:
                out.append(part.decode(charset or "utf-8", errors="replace"))
            except LookupError:
                out.append(part.decode("utf-8", errors="replace"))
        else:
            out.append(part)
    return re.sub(r"\s+", " ", "".join(out)).strip()


def _part_text(part) -> str:
    payload = part.get_payload(decode=True) or b""
    charset = part.get_content_charset() or "utf-8"
    try:
        return payload.decode(charset, errors="replace")
    except LookupError:
        return payload.decode("utf-8", errors="replace")


def parse_message(data: bytes) -> Parsed:
    msg = email.message_from_bytes(data)
    name, addr = email.utils.parseaddr(_decode(msg.get("From")))
    sender = f"{name} <{addr}>" if name and addr else (addr or name or "unknown")
    plain, html = None, None
    for part in msg.walk() if msg.is_multipart() else [msg]:
        if part.get_content_maintype() == "multipart" or part.get("Content-Disposition", "").startswith("attachment"):
            continue
        ctype = part.get_content_type()
        if ctype == "text/plain" and plain is None:
            plain = _part_text(part)
        elif ctype == "text/html" and html is None:
            html = _part_text(part)
    body = plain if plain is not None else (C.html_to_text(html) if html else "")
    return Parsed(sender, _decode(msg.get("Subject")) or "(no subject)", body.strip()[:BODY_CHARS],
                  (msg.get("Message-ID") or "").strip())


class MailSource(Protocol):
    def uidvalidity(self) -> int: ...
    def fetch_since(self, last_uid: int, limit: int) -> list[RawMail]: ...


class ImapSource:
    """Read-only IMAP. BODY.PEEK keeps messages unread on the server."""

    def __init__(self, host: str, port: int, user: str, password: str, timeout: float = 30):
        self.host, self.port, self.user, self.password, self.timeout = host, port, user, password, timeout
        self._conn = None
        self._closed = threading.Event()
        self.supports_idle = False

    def disconnect(self) -> None:
        conn, self._conn = self._conn, None
        self.supports_idle = False
        if conn:
            # Interrupt a blocking worker before closing its file. No concurrent IMAP commands.
            try:
                conn.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            conn.shutdown()

    def close(self) -> None:
        self._closed.set()
        self.disconnect()

    def _connect(self) -> imaplib.IMAP4_SSL:
        if self._closed.is_set():
            raise OSError("mail source closed")
        if self._conn is not None:
            return self._conn
        conn = imaplib.IMAP4_SSL(self.host, self.port, timeout=self.timeout)
        # An unbuffered file lets select() see every pending line, including SSL pending data.
        conn.file.close()
        conn.file = _ImapReader(conn.sock.makefile("rb", buffering=0))
        self._conn = conn
        try:
            if self._closed.is_set():
                raise OSError("mail source closed")
            try:
                conn.login(self.user, self.password)
            except imaplib.IMAP4.abort:
                raise
            except imaplib.IMAP4.error:
                raise MailAuthError("login rejected") from None  # server text may echo the login
            # Some providers (163) want an ID before SELECT; harmless elsewhere.
            try:
                conn.xatom("ID", '("name" "Wisp" "version" "0.1")')
            except imaplib.IMAP4.error:
                pass
            status, _ = conn.select("INBOX", readonly=True)
            if status != "OK":
                raise MailInboxError("cannot select inbox")
            status, caps = conn.capability()  # capabilities may change after login
            self.supports_idle = status == "OK" and b"IDLE" in b" ".join(caps).upper().split()
            if self._closed.is_set():
                raise OSError("mail source closed")
            return conn
        except BaseException:
            self.disconnect()
            raise

    def test(self) -> bool:
        """Log in once; returns whether the server offers IDLE (push) after login."""
        try:
            self._connect()
            return self.supports_idle
        finally:
            self.close()

    def uidvalidity(self) -> int:
        conn = self._connect()
        try:
            status, data = conn.status("INBOX", "(UIDVALIDITY)")
            m = re.search(rb"UIDVALIDITY (\d+)", data[0] or b"")
            return int(m.group(1)) if m else 0
        except BaseException:
            self.disconnect()
            raise

    def fetch_since(self, last_uid: int, limit: int) -> list[RawMail]:
        conn = self._connect()
        try:
            status, data = conn.uid("search", None, f"UID {last_uid + 1}:*")
            uids = [int(u) for u in (data[0] or b"").split() if int(u) > last_uid][-limit:]
            out = []
            for uid in uids:
                status, parts = conn.uid("fetch", str(uid), "(BODY.PEEK[])")
                raw = next((p[1] for p in parts if isinstance(p, tuple)), None)
                if raw:
                    out.append(RawMail(uid, raw))
            return out
        except BaseException:
            self.disconnect()
            raise

    def idle_wait(self, timeout: float = 25 * 60) -> bool:
        conn = self._connect()
        if not self.supports_idle:
            return False
        tag = conn._new_tag()
        signalled = False

        def read_line():
            line = conn.readline()
            if not line or line.upper().startswith(b"* BYE"):
                raise imaplib.IMAP4.abort("IDLE disconnected")
            return line

        def completed(line):
            if not line.startswith(tag + b" "):
                return False
            if line.split()[1].upper() != b"OK":
                raise imaplib.IMAP4.error("IDLE rejected")
            return True

        try:
            conn.sock.settimeout(self.timeout)
            conn.send(tag + b" IDLE\r\n")
            while True:
                line = read_line()
                signalled |= idle_exists(line)
                if line.startswith(b"+"):
                    break
                if completed(line):
                    raise imaplib.IMAP4.error("IDLE missing continuation")
            deadline = time.monotonic() + min(max(0, timeout), 25 * 60)
            while not signalled:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                if not conn.sock.pending() and not select.select([conn.sock], [], [], remaining)[0]:
                    break
                line = read_line()
                if completed(line):
                    raise imaplib.IMAP4.abort("IDLE ended unexpectedly")
                signalled |= idle_exists(line)
            conn.send(b"DONE\r\n")
            while True:
                line = read_line()
                signalled |= idle_exists(line)
                if completed(line):
                    break
            conn.tagged_commands.pop(tag, None)
            conn.sock.settimeout(self.timeout)
            return signalled
        except BaseException:
            self.disconnect()  # never reuse a socket/file after a timeout or incomplete IDLE
            raise


class MailSync:
    """Polls the bound mailbox and stores new mail; `on_new(mail_row)` is called for each (not on first sync)."""

    def __init__(self, db, store, source: MailSource, account: str, on_new=None, interval: float = 60,
                 account_id: str | None = None):
        self.db, self.store, self.source, self.account = db, store, source, account
        self.on_new, self.interval = on_new, max(float(MIN_POLL), float(interval))
        self.task: asyncio.Task | None = None
        self.account_id = account_id
        self.idle_failures = 0
        self.connected, self.auth_failed, self.error = False, False, None

    async def sync_once(self) -> list[int]:
        states = self.store.data.setdefault("sync", {})
        state = states.setdefault(self.account_id, {}) if self.account_id is not None else states
        validity = await self._call(self.source.uidvalidity)
        first = "last_uid" not in state or state.get("uidvalidity") != validity
        last_uid = 0 if first else int(state["last_uid"])
        raws = await self._call(self.source.fetch_since, last_uid, FIRST_SYNC if first else 200)
        new_ids = []
        for raw in raws:
            last_uid = max(last_uid, raw.uid)
            if self.db.one("SELECT id FROM mail WHERE account=? AND uid=?", (self.account, raw.uid)):
                continue
            p = parse_message(raw.data)
            mid = C.mail_receive(self.db, p.sender, p.subject, p.body, emit=not first)  # old mail wakes nothing
            self.db.update("mail", mid, source="imap", account=self.account, uid=raw.uid, message_id=p.message_id)
            new_ids.append(mid)
        state.update(uidvalidity=validity, last_uid=last_uid)
        self.store.save()
        if not first and self.on_new:
            for mid in new_ids:
                await self.on_new(self.db.get("mail", mid))
        return new_ids

    async def _call(self, method, *args):
        worker = asyncio.create_task(asyncio.to_thread(method, *args))
        try:
            return await asyncio.shield(worker)
        except asyncio.CancelledError:
            if hasattr(self.source, "close"):
                self.source.close()
            await asyncio.gather(worker, return_exceptions=True)
            raise

    @property
    def status(self) -> str:
        """What the Settings page shows: connecting | idle | poll | retrying | login_failed."""
        if self.auth_failed:
            return "login_failed"
        if self.error:
            return "retrying"
        return self.mode if self.connected else "connecting"

    @property
    def mode(self) -> str:
        if self.idle_failures >= IDLE_GIVE_UP:
            return "poll"
        return "idle" if callable(getattr(self.source, "idle_wait", None)) and getattr(self.source, "supports_idle", True) else "poll"

    async def _idle(self, timeout: float) -> bool:
        """One IDLE round; after IDLE_GIVE_UP failures in a row this sync falls back to polling."""
        try:
            arrived = await self._call(self.source.idle_wait, timeout)
        except asyncio.CancelledError:
            raise
        except Exception:
            self.idle_failures += 1
            raise
        self.idle_failures = 0
        return arrived

    async def run(self) -> None:
        delay = self.interval
        synced = False
        next_safety = 0
        while True:
            try:
                if not synced:
                    await self.sync_once()
                    synced, self.connected, self.error = True, True, None
                    next_safety = time.monotonic() + SAFETY_SYNC
                if self.mode == "idle":
                    arrived = await self._idle(max(0, next_safety - time.monotonic()))
                    if arrived or time.monotonic() >= next_safety:
                        await self.sync_once()
                        next_safety = time.monotonic() + SAFETY_SYNC
                else:
                    await asyncio.sleep(self.interval)
                    await self.sync_once()
                delay = self.interval
                self.connected, self.error, self.failures = True, None, 0
            except asyncio.CancelledError:
                raise
            except Exception as e:  # never log credentials or server text: only the error type
                self.failures = getattr(self, "failures", 0) + 1
                if hasattr(self.source, "disconnect"):
                    self.source.disconnect()
                if isinstance(e, MailAuthError):
                    # Retrying a wrong password can lock the mailbox; wait for the user to save a new one.
                    self.connected, self.error, self.auth_failed = False, explain(e), True
                    self.db.log("channel_error", "Mail login rejected; sync stopped until the app password is updated")
                    return
                # Servers drop idle connections now and then (an IMAP "abort"); a quiet reconnect is normal. It only
                # counts as a problem (status + log) when it keeps failing.
                dropped = isinstance(e, imaplib.IMAP4.abort) and self.failures < 3
                synced = False
                if dropped:
                    await asyncio.sleep(RECONNECT)
                    continue
                self.connected, self.error = False, explain(e)
                self.db.log("channel_error", f"Mail sync failed ({type(e).__name__}); retrying")
                delay = min(delay * 2, 900)
                await asyncio.sleep(delay)

    def start(self) -> None:
        self.task = asyncio.create_task(self.run())

    async def stop(self) -> None:
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None
        if hasattr(self.source, "close"):
            self.source.close()
