"""Mailbox binding service: account settings (PrivateStore, password write-only), sync lifecycle, API."""
from __future__ import annotations

import asyncio
import re
import uuid

from fastapi import Body, HTTPException

from .channels.storage import PrivateStore, protect_logs, unprotect_logs
from .mailnotify import MUTE_FIELDS, MailNotifier
from .mailsync import MIN_POLL, PRESETS, ImapSource, MailSync, explain

EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
HOST = re.compile(r"^[A-Za-z0-9.-]{1,253}$")


class MailService:
    def __init__(self, cfg, agent):
        self.agent, self.db = agent, agent.db
        self.store = PrivateStore(cfg.data_dir, "mail")
        self.syncs: dict[str, MailSync] = {}
        self.log_handles = {}
        self.lock = asyncio.Lock()
        if "account" in self.store.data:
            legacy = self.store.data.pop("account")
            if "accounts" not in self.store.data:
                accounts = [{**legacy, "id": uuid.uuid4().hex, "label": legacy.get("label", "")}] if legacy else []
                self.store.data["accounts"] = accounts
                state = self.store.data.get("sync", {})
                self.store.data["sync"] = {accounts[0]["id"]: state} if accounts and state else {}
            self.store.save()

    # -- settings ---------------------------------------------------------------------------
    @property
    def account(self) -> dict:
        return self.accounts[0] if self.accounts else {}

    @property
    def accounts(self) -> list[dict]:
        return self.store.data.setdefault("accounts", [])

    @property
    def sync(self) -> MailSync | None:
        return self.syncs.get(self.account.get("id"))

    def find(self, aid: str) -> dict:
        account = next((a for a in self.accounts if a["id"] == aid), None)
        if account is None:
            raise HTTPException(404, "mailbox not found")
        return account

    def mutes(self) -> list[dict]:
        return self.store.data.setdefault("mutes", [])

    def notify_settings(self, aid: str | None = None) -> dict:
        a = self.find(aid) if aid is not None else self.account
        return {"notify": a.get("notify", True), "triage": a.get("triage", True), "mutes": self.mutes(),
                "label": a.get("label", ""),
                "language": self.db.profile().get("language", "en")}

    def public(self, account: dict | None = None) -> dict:
        a = self.account if account is None else account
        sync = self.syncs.get(a.get("id"))
        return {"id": a.get("id"), "label": a.get("label", ""),
                "preset": a.get("preset", "qq"), "email": a.get("email", ""), "host": a.get("host", ""),
                "port": a.get("port", 993), "configured": bool(a.get("email") and a.get("password")),
                "poll_seconds": a.get("poll_seconds", 60), "notify": a.get("notify", True),
                "triage": a.get("triage", True),
                "running": bool(sync and sync.task and not sync.task.done()),
                "mode": sync.mode if sync else "poll",
                "status": sync.status if sync else "stopped",
                "error": sync.error if sync else None,
                "last_uid": self.store.data.get("sync", {}).get(a.get("id"), {}).get("last_uid")}

    def source(self, account: dict | None = None) -> ImapSource | None:
        a = self.account if account is None else account
        if not (a.get("email") and a.get("password")):
            return None
        host, port = PRESETS.get(a.get("preset"), (a.get("host"), a.get("port", 993)))
        return ImapSource(host, int(port), a["email"], a["password"])

    # -- lifecycle --------------------------------------------------------------------------
    async def start(self, aid: str | None = None) -> None:
        for a in ([self.find(aid)] if aid is not None else self.accounts):
            if a["id"] in self.syncs:
                continue
            src = self.source(a)
            if src is None:
                continue
            self.log_handles[a["id"]] = protect_logs([a.get("password")])
            notifier = MailNotifier(self.agent, lambda key=a["id"]: self.notify_settings(key))
            sync = MailSync(self.db, self.store, src, a["email"], notifier.handle,
                            a.get("poll_seconds", 60), account_id=a["id"])
            self.syncs[a["id"]] = sync
            sync.start()

    async def stop(self, aid: str | None = None) -> None:
        keys = [aid] if aid is not None else list(self.syncs)
        for key in keys:
            sync = self.syncs.pop(key, None)
            if sync:
                await sync.stop()
            handle = self.log_handles.pop(key, None)
            if handle:
                unprotect_logs(handle)

    def validate(self, data: dict, previous: dict) -> dict:
        a = dict(previous)
        preset = data.get("preset", a.get("preset", "qq"))
        if not isinstance(preset, str) or preset not in (*PRESETS, "custom"):
            raise HTTPException(400, "unknown provider")
        mail = str(data.get("email", a.get("email", ""))).strip()
        if not EMAIL.fullmatch(mail):
            raise HTTPException(400, "invalid email address")
        if any(other["email"].casefold() == mail.casefold() and other["id"] != a.get("id") for other in self.accounts):
            raise HTTPException(409, "mailbox already bound")
        if preset == "custom":
            host, port = str(data.get("host", a.get("host", ""))).strip(), data.get("port", a.get("port", 993))
            if not HOST.fullmatch(host) or type(port) is not int or not 1 <= port <= 65535:
                raise HTTPException(400, "custom provider needs a host and port")
        else:
            host, port = PRESETS[preset]
        # Saved credentials must not silently move to a different login/server.
        old_endpoint = (previous.get("email"), *PRESETS.get(previous.get("preset"),
                        (previous.get("host"), previous.get("port", 993))))
        if old_endpoint != (mail, host, port):
            a.pop("password", None)
        pw = data.get("password")
        # Google shows app passwords in groups ("abcd efgh ijkl mnop"); no provider uses real spaces in them.
        if isinstance(pw, str):
            pw = "".join(pw.split()) or None  # blank means "keep the saved one"
        if pw is not None:
            if not isinstance(pw, str) or len(pw) > 256 or not all(33 <= ord(c) < 127 for c in pw):
                raise HTTPException(400, "The app password should be letters, digits and symbols only (spaces are removed automatically).")
            a["password"] = pw
        poll = data.get("poll_seconds", a.get("poll_seconds", 60))
        if type(poll) is not int or not MIN_POLL <= poll <= 3600:
            raise HTTPException(400, f"poll_seconds must be {MIN_POLL}..3600")
        label = data.get("label", a.get("label", ""))
        if not isinstance(label, str) or len(label) > 100 or any(ord(c) < 32 for c in label):
            raise HTTPException(400, "label must be at most 100 characters without control characters")
        for flag in ("notify", "triage"):
            if flag in data:
                if not isinstance(data[flag], bool):
                    raise HTTPException(400, f"{flag} must be true/false")
                a[flag] = data[flag]
        a.update(id=a.get("id") or uuid.uuid4().hex, preset=preset, email=mail, host=host, port=port,
                 poll_seconds=poll, label=label.strip())
        return a

    async def save_account(self, data: dict, aid: str | None = None) -> dict:
        async with self.lock:
            old = self.find(aid) if aid is not None else {}
            a = self.validate(data, old)
            if aid is not None:
                await self.stop(aid)
                old_server = PRESETS.get(old.get("preset"), (old.get("host"), old.get("port", 993)))
                if a["email"] != old.get("email") or old_server != (a["host"], a["port"]):
                    self.store.data.setdefault("sync", {}).pop(aid, None)
                self.accounts[self.accounts.index(old)] = a
            else:
                self.accounts.append(a)
            self.store.save()
            self.db.log("settings", "Updated a bound mailbox")
            await self.start(a["id"])
            return self.public(a)

    async def delete_account(self, aid: str) -> dict:
        async with self.lock:
            a = self.find(aid)
            await self.stop(aid)
            self.accounts.remove(a)
            self.store.data.setdefault("sync", {}).pop(aid, None)
            self.store.save()
            return {"ok": True}

    async def test_account(self, a: dict) -> dict:
        src = self.source(a)
        if src is None:
            raise HTTPException(409, "enter the email address and app password first")
        handle = protect_logs([a.get("password")])
        try:
            idle = bool(await asyncio.to_thread(src.test))
        except Exception as e:  # never echo server text: it can contain the login
            raise HTTPException(400, explain(e))
        finally:
            unprotect_logs(handle)
        # A working login revives a sync that stopped on a rejected password.
        sync = self.syncs.get(a.get("id"))
        if sync and sync.auth_failed:
            async with self.lock:
                await self.stop(a["id"])
                await self.start(a["id"])
        return {"ok": True, "idle": idle}

    # -- API --------------------------------------------------------------------------------
    def routes(self, app) -> None:
        @app.get("/api/mail/accounts")
        async def get_accounts():
            return [self.public(a) for a in self.accounts]

        @app.post("/api/mail/accounts")
        async def add_account(data: dict = Body(...)):
            return await self.save_account(data)

        @app.put("/api/mail/accounts/{aid}")
        async def update_account(aid: str, data: dict = Body(...)):
            return await self.save_account(data, aid)

        @app.delete("/api/mail/accounts/{aid}")
        async def remove_account(aid: str):
            return await self.delete_account(aid)

        @app.post("/api/mail/accounts/{aid}/test")
        async def test_mailbox(aid: str):
            return await self.test_account(self.find(aid))

        # Compatibility: the singular endpoint always targets the first mailbox.
        @app.get("/api/mail/account")
        async def get_account():
            return self.public()

        @app.put("/api/mail/account")
        async def put_account(data: dict = Body(...)):
            if data.get("email") == "":
                if self.account:
                    await self.delete_account(self.account["id"])
                return self.public()
            return await self.save_account(data, self.account.get("id"))

        @app.delete("/api/mail/account")
        async def delete_account():
            if self.account:
                await self.delete_account(self.account["id"])
            return self.public()

        @app.post("/api/mail/account/test")
        async def test_account():
            return await self.test_account(self.account)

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
