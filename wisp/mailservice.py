"""Mailbox binding service: account settings (PrivateStore, password write-only), sync lifecycle, API."""
from __future__ import annotations

import asyncio
import re

from fastapi import Body, HTTPException

from .channels.storage import PrivateStore, protect_logs, unprotect_logs
from .mailnotify import MUTE_FIELDS, MailNotifier
from .mailsync import PRESETS, ImapSource, MailSync

EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
HOST = re.compile(r"^[A-Za-z0-9.-]{1,253}$")


class MailService:
    def __init__(self, cfg, agent):
        self.agent, self.db = agent, agent.db
        self.store = PrivateStore(cfg.data_dir, "mail")
        self.sync: MailSync | None = None
        self.log_handle = None
        self.notifier = MailNotifier(agent, self.notify_settings)

    # -- settings ---------------------------------------------------------------------------
    @property
    def account(self) -> dict:
        return self.store.data.setdefault("account", {})

    def mutes(self) -> list[dict]:
        return self.store.data.setdefault("mutes", [])

    def notify_settings(self) -> dict:
        a = self.account
        return {"notify": a.get("notify", True), "triage": a.get("triage", True), "mutes": self.mutes(),
                "language": self.db.profile().get("language", "en")}

    def public(self) -> dict:
        a = self.account
        return {"preset": a.get("preset", "qq"), "email": a.get("email", ""), "host": a.get("host", ""),
                "port": a.get("port", 993), "configured": bool(a.get("email") and a.get("password")),
                "poll_seconds": a.get("poll_seconds", 60), "notify": a.get("notify", True),
                "triage": a.get("triage", True), "running": self.sync is not None,
                "mode": self.sync.mode if self.sync else "poll",
                "last_uid": self.store.data.get("sync", {}).get("last_uid")}

    def source(self) -> ImapSource | None:
        a = self.account
        if not (a.get("email") and a.get("password")):
            return None
        host, port = PRESETS.get(a.get("preset"), (a.get("host"), a.get("port", 993)))
        return ImapSource(host, int(port), a["email"], a["password"])

    # -- lifecycle --------------------------------------------------------------------------
    async def start(self) -> None:
        src = self.source()
        if src is None:
            return
        self.log_handle = protect_logs([self.account.get("password")])
        self.sync = MailSync(self.db, self.store, src, self.account["email"], self.notifier.handle,
                             self.account.get("poll_seconds", 60))
        self.sync.start()

    async def stop(self) -> None:
        if self.sync:
            await self.sync.stop()
            self.sync = None
        if self.log_handle:
            unprotect_logs(self.log_handle)
            self.log_handle = None

    # -- API --------------------------------------------------------------------------------
    def routes(self, app) -> None:
        @app.get("/api/mail/account")
        async def get_account():
            return self.public()

        @app.put("/api/mail/account")
        async def put_account(data: dict = Body(...)):
            a = dict(self.account)
            preset = data.get("preset", a.get("preset", "qq"))
            if preset not in (*PRESETS, "custom"):
                raise HTTPException(400, "unknown provider")
            mail = str(data.get("email", a.get("email", ""))).strip()
            if mail and not EMAIL.match(mail):
                raise HTTPException(400, "invalid email address")
            if preset == "custom":
                host, port = str(data.get("host", a.get("host", ""))).strip(), data.get("port", a.get("port", 993))
                if not HOST.match(host) or not isinstance(port, int) or not 1 <= port <= 65535:
                    raise HTTPException(400, "custom provider needs a host and port")
                a.update(host=host, port=port)
            pw = data.get("password")
            if pw is not None:
                if not isinstance(pw, str) or len(pw) > 256 or any(c.isspace() for c in pw):
                    raise HTTPException(400, "invalid app password")
                a["password"] = pw
            poll = data.get("poll_seconds", a.get("poll_seconds", 60))
            if not isinstance(poll, int) or not 30 <= poll <= 3600:
                raise HTTPException(400, "poll_seconds must be 30..3600")
            for flag in ("notify", "triage"):
                if flag in data:
                    if not isinstance(data[flag], bool):
                        raise HTTPException(400, f"{flag} must be true/false")
                    a[flag] = data[flag]
            if a.get("email") != mail:
                self.store.data.pop("sync", None)  # another mailbox: start over
            a.update(preset=preset, email=mail, poll_seconds=poll)
            await self.stop()
            self.store.data["account"] = a
            self.store.save()
            self.db.log("settings", "Updated the bound mailbox" if mail else "Removed the bound mailbox")
            await self.start()
            return self.public()

        @app.delete("/api/mail/account")
        async def delete_account():
            await self.stop()
            self.store.data.pop("account", None)
            self.store.data.pop("sync", None)
            self.store.save()
            return self.public()

        @app.post("/api/mail/account/test")
        async def test_account():
            src = self.source()
            if src is None:
                raise HTTPException(409, "enter the email address and app password first")
            try:
                await asyncio.to_thread(src.test)
            except Exception as e:  # never echo server text: it can contain the login
                raise HTTPException(400, f"login failed ({type(e).__name__}); check the app password and IMAP setting")
            return {"ok": True}

        @app.get("/api/mail/mutes")
        async def list_mutes():
            return self.mutes()

        @app.post("/api/mail/mutes")
        async def add_mute(data: dict = Body(...)):
            return self.add_mute(data.get("field"), data.get("value"))

        @app.delete("/api/mail/mutes/{rid}")
        async def delete_mute(rid: int):
            if not self.remove_mute(rid):
                raise HTTPException(404, "rule not found")
            return self.mutes()

    def add_mute(self, field, value) -> dict:
        value = str(value or "").strip()
        if field not in MUTE_FIELDS or not 1 <= len(value) <= 200:
            raise HTTPException(400, f"field must be one of {MUTE_FIELDS} and value 1-200 characters")
        rules = self.mutes()
        rule = {"id": max([r["id"] for r in rules], default=0) + 1, "field": field, "value": value}
        rules.append(rule)
        self.store.save()
        return rule

    def remove_mute(self, rid: int) -> bool:
        rules = self.mutes()
        keep = [r for r in rules if r["id"] != rid]
        if len(keep) == len(rules):
            return False
        self.store.data["mutes"] = keep
        self.store.save()
        return True
