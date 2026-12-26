"""HTTP API + SSE + static web client."""
from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import mimetypes
import re
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import avatar, browser, career, connectors, experience, feed, habits, handoff, ideas, proactive, servers, todos, trace, uploads
from .agent import Agent, workspace_listing
from .brain import Brain, DemoBrain, OpenAIBrain, RoutedBrain
from .clock import Clock, available_zones, resolve_tz
from .channels.service import Channels
from .mailservice import MailService
from .config import Config
from .db import DB
from .events import EventBus
from .scheduler import Scheduler
from .sentinel import ALWAYS_ON, CONNECTORS, DEFAULT_MODES, SCOPE_LABELS, Sentinel
from .tools import MEMORY_NAME, add_subscription, create_goal, create_task, note_removed, task_when

# Windows' registry often maps .js to text/plain, which browsers refuse for module scripts.
mimetypes.add_type("text/javascript", ".js")
mimetypes.add_type("text/javascript", ".mjs")
mimetypes.add_type("text/css", ".css")

WEB = Path(__file__).resolve().parent.parent / "web"
PROACTIVITY = ("off", "low", "normal", "high")
GOAL_LOG_PAGE = 20  # progress-log entries sent with /api/goals; the rest load on demand


class Text(BaseModel):
    text: str = Field(max_length=20000)


USER_CONNECTORS = [c for c in CONNECTORS if c not in ALWAYS_ON]
ARTIFACT_CSP = ("sandbox allow-scripts allow-forms; default-src 'none'; script-src 'unsafe-inline'; "
                "style-src 'unsafe-inline'; img-src data:; form-action 'none'; base-uri 'none'; "
                "frame-ancestors 'self'")
SECRET_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
COLOR = re.compile(r"^#[0-9a-fA-F]{3,8}$")


def _str(data: dict, key: str, *, required: bool = False, max_len: int = 200, min_len: int = 0,
         default: Any = None) -> Any:
    """Typed field access: wrong types become 400s instead of 500s."""
    if key not in data or data[key] is None:
        if required:
            raise HTTPException(400, f"{key} is required")
        return default
    v = data[key]
    if not isinstance(v, str):
        raise HTTPException(400, f"{key} must be a string")
    v = v.strip()
    if len(v) < min_len or (required and not v):
        raise HTTPException(400, f"{key} must not be empty")
    if len(v) > max_len:
        raise HTTPException(400, f"{key} is too long (max {max_len})")
    return v


def _int(data: dict, key: str, lo: int, hi: int, *, required: bool = False, default: Any = None) -> Any:
    if key not in data or data[key] is None:
        if required:
            raise HTTPException(400, f"{key} is required")
        return default
    v = data[key]
    if isinstance(v, bool) or not isinstance(v, int):
        raise HTTPException(400, f"{key} must be a whole number")
    if not lo <= v <= hi:
        raise HTTPException(400, f"{key} must be between {lo} and {hi}")
    return v


def _bool01(data: dict, key: str) -> Any:
    if key not in data:
        return None
    v = data[key]
    if isinstance(v, bool) or v in (0, 1):
        return int(v)
    raise HTTPException(400, f"{key} must be true/false")


class Onboarding(BaseModel):
    name: str
    avatar: str = "🌀"
    color: str = "#7c5cff"
    vibe: str = ""
    connectors: list[str] = []
    starter_tasks: list[str] = []


def _one_brain(cfg: Config) -> Brain:
    if cfg.brain in ("openai", "deepseek"):
        s = cfg.llm_settings()
        return OpenAIBrain(s["base_url"], s["model"], s["api_key"], cfg.llm_timeout,
                           reasoning_replay=s["reasoning_replay"], name=cfg.brain,
                           context_window=s["context_window"])
    return DemoBrain()


def make_brain(cfg: Config) -> Brain:
    if not (cfg.planner or cfg.executor):
        return _one_brain(cfg)
    if not (cfg.planner and cfg.executor):
        logging.getLogger("wisp").warning("Only %s is set; the %s tier uses WISP_BRAIN=%s",
                                          "WISP_PLANNER" if cfg.planner else "WISP_EXECUTOR",
                                          "executor" if cfg.planner else "planner", cfg.brain)
    return RoutedBrain(_one_brain(cfg.role_config("planner")), _one_brain(cfg.role_config("executor")))


STARTER_TASKS = {
    "inbox": ("Watch my inbox", "Check the inbox for unread emails and report what's new.", 60),
    "week": ("Weekly planning", "Look at the calendar for the next 7 days and summarize the week.", 10080),
    "stretch": ("Reminder: stand up and stretch", "Remind the user: stand up and stretch", 120),
}


def create_app(cfg: Config | None = None, brain: Brain | None = None, clock: Clock | None = None) -> FastAPI:
    cfg = cfg or Config()
    brain = brain or make_brain(cfg)  # fail on bad brain config (e.g. missing API key) before touching the DB
    db = DB(cfg.db_path, clock)
    connectors.seed(db)
    # A pending approval belongs to a run that died with the previous process: nothing waits on it.
    db.execute("UPDATE approvals SET status='expired', decided=? WHERE status='pending'", (db.clock.now(),))
    # A run still marked running was cut off when Wisp last closed: it is not running any more.
    db.execute("UPDATE task_runs SET status='stopped', finished=?, summary=CASE WHEN summary='' "
               "THEN 'Interrupted: Wisp was closed while this ran' ELSE summary END WHERE status='running'",
               (db.clock.now(),))
    feed.localize_prompt(db)  # the default feed prompt follows the interface language
    bus = EventBus()
    sentinel = Sentinel(db, bus, allow_private_egress=cfg.allow_private_egress)
    agent = Agent(cfg, db, bus, sentinel, brain)
    scheduler = Scheduler(db, agent, cfg.scheduler_tick)
    channels = Channels(cfg, agent)
    mail = MailService(cfg, agent)
    db.mail_service = mail  # the agent's mail_mute tools edit the same rules

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        try:
            await channels.start()
            if cfg.scheduler_enabled:
                await mail.start()
                scheduler.start()
            await agent.workflows.resume_all()  # workflows a restart cut off continue from their checkpoint
            fresh = asyncio.create_task(agent.browser.user_edge.keep_fresh())  # pairing code for the extension
            yield
            fresh.cancel()
        finally:
            await agent.close_compression()
            await agent.browser.close()
            await agent.workflows.close()
            await agent.mcp.close_all()
            await channels.stop()
            await mail.stop()
            await scheduler.stop()
            for t in list(agent.runs.values()):
                t.cancel()

    app = FastAPI(title="Wisp", lifespan=lifespan)
    app.state.cfg, app.state.db, app.state.bus = cfg, db, bus
    app.state.sentinel, app.state.agent, app.state.scheduler = sentinel, agent, scheduler
    app.state.channels = channels
    channels.routes(app)
    from .browser_extension import routes as extension_routes
    extension_routes(app, agent.browser.extension)
    app.state.mail = mail
    mail.routes(app)

    allowed_hosts = {"127.0.0.1", "localhost", "[::1]", "testserver", *cfg.allowed_hosts}

    @app.middleware("http")
    async def request_guard(request: Request, call_next):
        host = request.headers.get("host", "")
        host = host[:host.index("]") + 1] if host.startswith("[") else host.split(":")[0]
        if host.lower() not in allowed_hosts:  # blocks DNS-rebinding style access
            return JSONResponse({"detail": f"host '{host}' not allowed"}, status_code=400)
        if (request.url.path.startswith("/api/") and request.method not in ("GET", "HEAD", "OPTIONS")
                and request.headers.get("x-wisp") != "1"):
            # A custom header can't be sent cross-site without a CORS preflight we never grant.
            return JSONResponse({"detail": "missing X-Wisp header"}, status_code=403)
        response = await call_next(request)
        if request.url.path == "/" or request.url.path.startswith("/static/"):
            response.headers.setdefault("Cache-Control", "no-cache")  # always revalidate: no stale UI after upgrades
        return response

    def need(row: Any, what: str = "item") -> Any:
        if row is None:
            raise HTTPException(404, f"{what} not found")
        return row

    @app.get("/api/mail/messages")
    def recent_mail():
        from .guard import filter_sensitive_email
        return [{**r, "subject": filter_sensitive_email(r["subject"])[0]}
                for r in connectors.mail_list(db, limit=50)]

    # ---------------------------------------------------------------- state & profile
    @app.get('/api/files/folders')
    def accessible_folders():
        return agent.files.folders()

    @app.post('/api/files/folders')
    def add_accessible_folder(data: dict = Body(...)):
        try:
            folder = agent.files.add(_str(data, 'path', required=True, max_len=4096))
        except (PermissionError, ValueError) as e:
            raise HTTPException(400, str(e))
        except OSError:
            raise HTTPException(400, 'Folder is unavailable')
        bus.publish('folders')
        return folder

    @app.delete('/api/files/folders/{fid}')
    def remove_accessible_folder(fid: str):
        need(db.get('accessible_folders', fid), 'folder')
        db.execute('DELETE FROM accessible_folders WHERE id=?', (fid,))
        target = f'folder:{fid}'
        db.execute("DELETE FROM grants WHERE connector='files' AND target=?", (target,))
        for row in db.all("SELECT id FROM approvals WHERE connector='files' AND target=? AND status='pending'", (target,)):
            sentinel.expire(row['id'])
        bus.publish('folders')
        return {'ok': True}

    @app.get("/api/state")
    def state():
        pending = db.all("SELECT * FROM approvals WHERE status='pending' ORDER BY id")
        nxt = db.one("SELECT title, next_run FROM tasks WHERE enabled=1 ORDER BY next_run")
        return {
            "profile": db.profile(), "status": agent.status,
            "busy": agent._active > 0 or any(agent.is_running(tid) for tid in agent.runs), "brain": agent.brain.name,
            "threads": db.all("SELECT * FROM threads WHERE archived=0 ORDER BY kind='main' DESC, pinned DESC, id DESC"),
            "running": [tid for tid in agent.runs if agent.is_running(tid)],
            "pending_approvals": pending, "next_task": nxt,
            "browser_extension": agent.browser.extension.status(),
            "spaces": db.all("SELECT * FROM spaces ORDER BY id"),
            "counts": {"ideas": db.one("SELECT COUNT(*) n FROM ideas WHERE status='new'")["n"],
                       "goals": db.one("SELECT COUNT(*) n FROM goals WHERE parent_id IS NULL AND status='active'")["n"]},
        }

    @app.post("/api/onboarding")
    def onboarding(o: Onboarding):
        if not o.name.strip():
            raise HTTPException(400, "name required")
        db.update("profile", 1, name=o.name.strip()[:40], avatar=o.avatar[:8], color=o.color[:16],
                  vibe=o.vibe.strip()[:300] or db.profile()["vibe"], onboarded=1)
        for c in o.connectors:
            if c in USER_CONNECTORS:
                db.execute("UPDATE connections SET connected=1 WHERE id=?", (c,))
        for key in o.starter_tasks:
            if key in STARTER_TASKS:
                title, instr, every = STARTER_TASKS[key]
                if not db.one("SELECT id FROM tasks WHERE title=?", (title,)):
                    create_task(db, title, instr, every, first_run_in=5)
        ident = cfg.workspace / "memory" / "identity.md"
        ident.write_text(ident.read_text(encoding="utf-8").replace("I am Wisp,", f"I am {o.name.strip()},", 1)
                         if ident.exists() else f"# Identity\nI am {o.name}.\n", encoding="utf-8")
        ideas.generate(db)
        db.log("onboarding", f"Met your new agent, {o.name.strip()}")
        bus.publish("profile")
        return db.profile()

    @app.put("/api/profile")
    def update_profile(data: dict = Body(...)):
        allowed = {"name": _str(data, "name", max_len=40, min_len=1), "avatar": _str(data, "avatar", max_len=8, min_len=1),
                   "color": _str(data, "color", max_len=16), "vibe": _str(data, "vibe", max_len=300),
                   "proactivity": _str(data, "proactivity", max_len=10), "language": _str(data, "language", max_len=5)}
        allowed = {k: v for k, v in allowed.items() if v is not None}
        if "proactivity" in allowed and allowed["proactivity"] not in PROACTIVITY:
            raise HTTPException(400, f"proactivity must be one of {PROACTIVITY}")
        if "language" in allowed and allowed["language"] not in ("en", "zh"):
            raise HTTPException(400, "language must be 'en' or 'zh'")
        if "color" in allowed and not COLOR.match(allowed["color"]):
            raise HTTPException(400, "color must be a hex colour like #5b4bff")
        if "timezone" in data:
            tz = data["timezone"] if isinstance(data["timezone"], str) else None
            try:
                resolve_tz(tz)
            except ValueError:
                tz = None
            if tz is None:
                raise HTTPException(400, "unknown time zone")
            allowed["timezone"] = tz
        changed_language = "language" in allowed and allowed["language"] != db.profile().get("language")
        db.update("profile", 1, **allowed)
        if "timezone" in allowed:
            db.apply_timezone()  # every 'today' / 'now' (prompt, check-ins, push window, board) follows it
        if changed_language:
            connectors.relocalize_demo(db)  # untouched sample mail/events follow the language
            feed.localize_prompt(db)
            ideas.generate(db)  # untouched suggestions are rewritten in the new language
            bus.publish("ideas")
        bus.publish("profile")
        return db.profile()

    @app.get("/api/timezones")
    def timezones():
        return {"current": db.profile().get("timezone", ""), "zones": available_zones(), "label": db.clock.zone_label()}

    @app.get("/api/proactive")
    def get_proactive():
        return proactive.get(db)

    @app.put("/api/proactive")
    async def put_proactive(data: dict = Body(...)):
        try:
            s = proactive.put(db, data)
        except ValueError as e:
            raise HTTPException(400, str(e))
        db.log("settings", "Updated proactive settings")
        if proactive.in_window(db, s):
            await agent.deliverer.flush()  # a widened window releases what was waiting
        return s

    # ---------------------------------------------------------------- workflows
    def _wf_view(wf: dict) -> dict:
        eng = agent.workflows
        return {**wf, "tokens_used": eng.used_tokens(wf["id"]), "nodes": eng.nodes(wf["id"])}

    @app.get("/api/workflows")
    def list_workflows():
        return [_wf_view(w) for w in db.all("SELECT * FROM workflows ORDER BY id DESC LIMIT 30")]

    @app.get("/api/workflows/{wid}")
    def get_workflow(wid: int):
        wf = agent.workflows.get(wid)
        if not wf:
            raise HTTPException(404, "no such workflow")
        return _wf_view(wf)

    @app.post("/api/workflows/{wid}/cancel")
    async def cancel_workflow(wid: int):
        if not agent.workflows.get(wid):
            raise HTTPException(404, "no such workflow")
        return _wf_view(await agent.workflows.cancel(wid))

    @app.post("/api/workflows/{wid}/resume")
    async def resume_workflow(wid: int, data: dict = Body(...)):
        """The user's answer to a plan review (the only way a waiting workflow continues)."""
        if not agent.workflows.get(wid):
            raise HTTPException(404, "no such workflow")
        if not isinstance(data.get("approve"), bool):
            raise HTTPException(400, "approve must be true or false")
        return _wf_view(await agent.workflows.resume(wid, data["approve"]))

    # ---------------------------------------------------------------- to-dos / desktop board
    @app.get("/api/board")
    def get_board():
        return todos.board(db)

    @app.post("/api/todos")
    def add_todo(data: dict = Body(...)):
        try:
            row = todos.add(db, data.get("text"), data.get("due", ""), source="user")
        except ValueError as e:
            raise HTTPException(400, str(e))
        bus.publish("todos")
        return row

    @app.patch("/api/todos/{tid}")
    def edit_todo(tid: int, data: dict = Body(...)):
        try:
            row = todos.update(db, tid, data)
        except KeyError:
            raise HTTPException(404, "to-do not found")
        except ValueError as e:
            raise HTTPException(400, str(e))
        bus.publish("todos")
        return row

    @app.delete("/api/todos/{tid}")
    def delete_todo(tid: int):
        need(db.get("todos", tid), "to-do")
        db.execute("DELETE FROM todos WHERE id=?", (tid,))
        bus.publish("todos")
        return {"ok": True}

    @app.get("/api/proactive/recent")
    def proactive_recent():
        return proactive.recent_activity(db)

    @app.get("/api/handoffs")
    def list_handoffs():
        """What background work handed over and what happened to it (delivered / held / kept quiet, and why)."""
        return handoff.recent(db)

    # ---------------------------------------------------------------- avatar (candidates → active)
    @app.get("/api/avatars")
    def list_avatars():
        active = db.profile().get("avatar_id")
        return [avatar.public(r, active) for r in db.all("SELECT * FROM avatars ORDER BY id DESC LIMIT 40")]

    @app.get("/api/avatars/{aid}/image")
    def avatar_image(aid: int):
        row = need(db.get("avatars", aid), "avatar")
        # Shown only via <img>/<image>; the headers also stop it acting as a page if opened directly.
        return Response(avatar.body(row), media_type=row["mime"], headers={
            # Revalidated, not immutable: SQLite may reuse a deleted avatar's id for the next one.
            "X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-cache",
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox"})

    @app.post("/api/avatars/upload")
    def upload_avatar(data: dict = Body(...)):
        try:
            raw = base64.b64decode(str(data.get("data", "")), validate=True)
            mime = avatar.sniff_image(raw)
        except (ValueError, binascii.Error) as e:
            raise HTTPException(400, str(e) if isinstance(e, ValueError) and "image" in str(e) else "invalid image")
        aid = avatar.create(db, "image", mime, base64.b64encode(raw).decode(), _str(data, "prompt", max_len=300) or "",
                            source="user")
        bus.publish("avatars")
        return avatar.public(db.get("avatars", aid), db.profile().get("avatar_id"))

    @app.post("/api/avatars/{aid}/activate")
    def activate_avatar(aid: int):
        need(db.get("avatars", aid), "avatar")
        avatar.activate(db, aid)  # the user's own click: no approval needed
        db.log("avatar", f"You switched to avatar #{aid}")
        bus.publish("profile")
        return db.profile()

    @app.post("/api/avatars/reset")
    def reset_avatar():
        avatar.activate(db, None)
        bus.publish("profile")
        return db.profile()

    @app.delete("/api/avatars/{aid}")
    def delete_avatar(aid: int):
        need(db.get("avatars", aid), "avatar")
        if db.profile().get("avatar_id") == aid:
            raise HTTPException(409, "that avatar is in use; switch to another one first")
        db.execute("DELETE FROM avatars WHERE id=?", (aid,))
        bus.publish("avatars")
        return {"ok": True}

    # ---------------------------------------------------------------- threads & chat
    @app.get("/api/threads")
    def threads():
        return db.all("SELECT * FROM threads WHERE archived=0 ORDER BY kind='main' DESC, pinned DESC, id DESC")

    @app.post("/api/threads")
    def new_thread(data: dict = Body(default={})):
        space_id = _int(data, "space_id", 1, 2**31)
        if space_id is not None:
            need(db.get("spaces", space_id), "space")
        tid = db.insert("threads", title=_str(data, "title", max_len=80) or "New side chat", kind="side",
                        space_id=space_id, created=db.clock.now())
        bus.publish("threads")
        return db.get("threads", tid)

    @app.patch("/api/threads/{tid}")
    def edit_thread(tid: int, data: dict = Body(...)):
        t = need(db.get("threads", tid), "thread")
        if t["kind"] == "main" and data.get("archived"):
            raise HTTPException(400, "the main thread can't be archived")
        changes = {"title": _str(data, "title", max_len=80, min_len=1), "archived": _bool01(data, "archived"),
                   "pinned": _bool01(data, "pinned")}
        db.update("threads", tid, **{k: v for k, v in changes.items() if v is not None})
        bus.publish("threads")
        return db.get("threads", tid)

    @app.get("/api/threads/{tid}/messages")
    def messages(tid: int, before: int | None = None, limit: int = 200):
        need(db.get("threads", tid), "thread")
        rows = db.all("SELECT * FROM messages WHERE thread_id=? AND id<? ORDER BY id DESC LIMIT ?",
                      (tid, before or 2**62, limit))
        for m in rows:  # an approval card shows its current state, even if it was decided elsewhere (pet, bot)
            if m["kind"] == "approval" and (m.get("meta") or {}).get("approval_id"):
                m["approval"] = db.get("approvals", m["meta"]["approval_id"])
        return list(reversed(rows))

    @app.post("/api/threads/{tid}/messages")
    async def send(tid: int, body: Text):
        t = need(db.get("threads", tid), "thread")
        if not body.text.strip():
            raise HTTPException(400, "empty message")
        if t["kind"] == "side" and t["title"] == "New side chat":
            db.update("threads", tid, title=body.text.strip()[:48])
            bus.publish("threads")
        return await agent.send(tid, body.text.strip())

    @app.post("/api/uploads")
    def upload_file(data: dict = Body(...)):
        """A file attached in chat: saved under files/uploads/, text pulled out of documents. The client then sends
        the message with the returned note line, which tells the agent where the file is."""
        try:
            raw = base64.b64decode(str(data.get("data", "")), validate=True)
        except (ValueError, binascii.Error):
            raise HTTPException(400, "invalid file data") from None
        try:
            info = uploads.save(cfg.workspace / "files", _str(data, "name", max_len=200) or "file", raw)
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        db.log("tool", f"You attached {info['path']}")
        return info

    @app.post("/api/threads/{tid}/stop")
    async def stop(tid: int):
        return {"stopped": await agent.stop(tid)}

    @app.delete("/api/messages/{mid}")
    def delete_message(mid: int):
        msg = need(db.get("messages", mid), "message")
        db.execute("DELETE FROM messages WHERE id=?", (mid,))
        if msg["role"] == "user":
            experience.forget_request(db, sentinel.redact_secrets(msg["content"]))  # as the copy was made
        db.execute("UPDATE experience_uses SET message_id=NULL WHERE message_id=?", (mid,))  # SQLite reuses the id
        bus.publish("message_deleted", id=mid)
        return {"ok": True}

    @app.get("/api/search")
    def search(q: str):
        like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        return db.all("SELECT m.*, t.title AS thread_title FROM messages m JOIN threads t ON t.id=m.thread_id "
                      "WHERE m.content LIKE ? ESCAPE '\\' AND m.kind IN ('text','proactive','options') ORDER BY m.id DESC LIMIT 50",
                      (like,))

    # ---------------------------------------------------------------- approvals & permissions
    @app.get("/api/approvals")
    def approvals(status: str | None = None):
        if status:
            return db.all("SELECT * FROM approvals WHERE status=? ORDER BY id DESC LIMIT 200", (status,))
        return db.all("SELECT * FROM approvals ORDER BY id DESC LIMIT 200")

    @app.post("/api/approvals/{aid}")
    def decide(aid: int, data: dict = Body(...)):
        decision = data.get("decision")
        if decision not in ("allow", "deny"):
            raise HTTPException(400, "decision must be allow or deny")
        try:
            return sentinel.decide(aid, decision == "allow", data.get("scope", "once"))
        except KeyError:
            raise HTTPException(404, "approval not found")
        except ValueError as e:
            raise HTTPException(409, str(e))

    @app.get("/api/permissions")
    def permissions():
        matrix = [{"connector": c, "label": meta["label"], "connected": sentinel.is_connected(c),
                   "classes": {cls: sentinel.mode(c, cls) for cls in meta["classes"]}}
                  for c, meta in CONNECTORS.items()]
        grants = db.all("SELECT * FROM grants ORDER BY id DESC")
        for g in grants:
            if g['connector'] == 'files' and g['target'].startswith('folder:'):
                g['folder_path'] = (db.get('accessible_folders', g['target'][7:]) or {}).get('path', '')
        return {"connectors": matrix, "defaults": DEFAULT_MODES, "scope_labels": SCOPE_LABELS,
                "grants": grants, "browse_freely": sentinel.browse_freely()}

    @app.put("/api/permissions/browse")
    def set_browse(data: dict = Body(...)):
        """The user's switch: read web pages without asking, even after private data was read (GET only)."""
        on = data.get("on")
        if not isinstance(on, bool):
            raise HTTPException(400, "on must be true/false")
        sentinel.set_browse_freely(on)
        db.log("settings", "Web pages: no longer asking after private data was read" if on else
               "Web pages: asking again after private data was read")
        released = 0
        if on:  # the page reads already waiting for an OK are exactly what was just allowed
            for a in db.all("SELECT * FROM approvals WHERE status='pending' AND connector='web' AND method='fetch'"):
                if str((a.get("params") or {}).get("method", "GET")).upper() == "GET" and "once" in (a.get("options") or []):
                    sentinel.decide(a["id"], True, "once")
                    released += 1
        return {**permissions(), "released": released}

    @app.put("/api/permissions")
    def set_permission(data: dict = Body(...)):
        c, cls, mode = data.get("connector"), data.get("action_class"), data.get("mode")
        if c not in CONNECTORS or cls not in CONNECTORS[c]["classes"]:
            raise HTTPException(400, "unknown connector/action class")
        try:
            sentinel.set_mode(c, cls, mode)
        except ValueError as e:
            raise HTTPException(400, str(e))
        db.log("settings", f"Set {c} {cls} to {mode}")
        return permissions()

    # Emergency stop for computer control: Ctrl+Alt+End (desktop app), the tray menu or Settings.
    @app.get("/api/computer")
    def computer_state():
        return {"stopped": sentinel.computer_stopped()}

    @app.post("/api/computer/stop")
    async def computer_stop():  # on the event loop: it resolves the waiting approvals
        denied = sentinel.set_computer_stopped(True)
        db.log("settings", "Computer control stopped (emergency stop)")
        bus.publish("computer", stopped=True)
        return {**computer_state(), "denied": denied}

    @app.post("/api/computer/resume")
    def computer_resume():
        sentinel.set_computer_stopped(False)
        db.log("settings", "Computer control turned back on")
        bus.publish("computer", stopped=False)
        return computer_state()

    @app.delete("/api/grants/{gid}")
    def revoke(gid: int):
        need(db.get("grants", gid), "grant")
        sentinel.revoke(gid)
        db.log("settings", f"Revoked grant #{gid}")
        return {"ok": True}

    # ---------------------------------------------------------------- connections & secure storage
    @app.get("/api/connections")
    def connections_list():
        return [{"id": c, "label": m["label"], "connected": sentinel.is_connected(c), "always_on": c in ALWAYS_ON}
                for c, m in CONNECTORS.items() if c != "self"]

    @app.post("/api/connections/{cid}")
    def set_connection(cid: str, data: dict = Body(...)):
        if cid not in USER_CONNECTORS:
            raise HTTPException(400, "unknown or fixed connector")
        if not isinstance(data.get("connected"), bool):
            raise HTTPException(400, "connected must be true or false")
        db.execute("INSERT INTO connections (id, connected) VALUES (?, ?) ON CONFLICT(id) DO UPDATE SET "
                   "connected=excluded.connected", (cid, int(bool(data.get("connected")))))
        db.log("settings", f"{'Connected' if data.get('connected') else 'Disconnected'} {CONNECTORS[cid]['label']}")
        return connections_list()

    # ---------------------------------------------------------------- MCP servers (the user's own systems)
    def _mcp_view(s: dict) -> dict:
        import json as _json
        env = _json.loads(s["env"] or "{}")
        stats = {r["tool"]: r for r in agent.mcp.stats(s["id"])}
        return {**s, "args": _json.loads(s["args"] or "[]"),
                # values typed in directly may be credentials: never sent back, only secret:NAME references
                "env": {k: (v if v.startswith("secret:") else "••••") for k, v in env.items()},
                "tools": [t | {"stats": stats.get(t["name"])} for t in agent.mcp.tools(s["id"])]}

    # ---------------------------------------------------------------- skills (installed by the user)
    @app.get("/api/skills")
    def skills_list():
        return agent.skills.all()

    @app.post("/api/skills")
    def skills_install(data: dict = Body(...)):
        from .skills import SkillError
        try:
            return agent.skills.install(_str(data, "path", max_len=1000) or "", replace=bool(data.get("replace")))
        except SkillError as e:
            raise HTTPException(400, str(e)) from None

    @app.patch("/api/skills/{sid}")
    def skills_edit(sid: int, data: dict = Body(...)):
        need(agent.skills.get(sid), "skill")
        if "enabled" in data:
            agent.skills.set_enabled(sid, bool(_bool01(data, "enabled")))
        return agent.skills.get(sid)

    @app.delete("/api/skills/{sid}")
    def skills_delete(sid: int):
        need(agent.skills.get(sid), "skill")
        agent.skills.remove(sid)
        return {"ok": True}

    @app.get("/api/mcp/stats")
    def mcp_stats(days: float = 30):
        return agent.mcp.stats(days=max(1.0, min(days, 90.0)))

    @app.get("/api/mcp/servers")
    def mcp_servers():
        return [_mcp_view(s) for s in agent.mcp.servers()]

    @app.post("/api/mcp/servers")
    async def mcp_add(data: dict = Body(...)):
        try:
            s = agent.mcp.add(data.get("name"), data.get("command"), data.get("args") or [], data.get("env") or {},
                              data.get("cwd") or "", _str(data, "description", max_len=300) or "")
        except ValueError as e:
            raise HTTPException(400, str(e))
        db.log("settings", f"Added MCP server “{s['name']}”: {s['command']}")
        try:
            await agent.mcp.refresh(s["id"])
        except Exception:  # noqa: BLE001 - saved anyway; the error is on the server row
            pass
        return _mcp_view(agent.mcp.server(s["id"]))

    @app.post("/api/mcp/servers/{sid}/refresh")
    async def mcp_refresh(sid: int):
        need(agent.mcp.server(sid), "server")
        try:
            await agent.mcp.refresh(sid)
        except Exception as e:  # noqa: BLE001
            raise HTTPException(502, str(e))
        return _mcp_view(agent.mcp.server(sid))

    @app.patch("/api/mcp/servers/{sid}")
    async def mcp_edit(sid: int, data: dict = Body(...)):
        s = need(agent.mcp.server(sid), "server")
        if "enabled" in data:
            db.update("mcp_servers", sid, enabled=_bool01(data, "enabled"))
            if not data["enabled"]:
                await agent.mcp.close(sid)
        if "description" in data:
            db.update("mcp_servers", sid, description=_str(data, "description", max_len=300) or "")
        for tool, mode in (data.get("tools") or {}).items():
            try:
                agent.mcp.set_mode(sid, str(tool), str(mode))
            except (ValueError, KeyError) as e:
                raise HTTPException(400, f"{tool}: {e}")
            db.log("settings", f"MCP {s['name']}/{tool}: {mode}")
        return _mcp_view(agent.mcp.server(sid))

    @app.delete("/api/mcp/servers/{sid}")
    async def mcp_delete(sid: int):
        s = need(agent.mcp.server(sid), "server")
        await agent.mcp.remove(sid)
        db.log("settings", f"Removed MCP server “{s['name']}”")
        return {"ok": True}

    # -- Background browser: settings are user-only, with no agent tools for changing them.
    def _browser_limit(data):
        limit = data.get("daily_pages", 60)
        if type(limit) is not int or not 1 <= limit <= 10000:
            raise HTTPException(400, "每天读取上限必须是 1–10000 的整数")
        return limit

    @app.get("/api/browser/sites")
    def browser_sites():
        db.execute("DELETE FROM browser_loads WHERE ts<?", (db.clock.now() - browser.RETENTION,))
        return {"sites": [browser.today(db, s) for s in db.all("SELECT * FROM browser_sites ORDER BY id")],
                "error": agent.browser.error, "window_open": agent.browser.visible,
                "extension": agent.browser.extension.status()}

    @app.post("/api/browser/sites")
    async def browser_add(data: dict = Body(...)):
        try:
            name = browser.site_domain(data.get("domain"))
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        limit = _browser_limit(data)
        async with agent.browser.lock:
            if db.one("SELECT 1 FROM browser_sites WHERE domain=?", (name,)):
                raise HTTPException(400, "这个网站已添加")
            sid = db.insert("browser_sites", domain=name, daily_pages=limit, created=db.clock.now())
        db.log("settings", f"Added browser site {name}")
        return db.get("browser_sites", sid)

    @app.patch("/api/browser/sites/{sid}")
    async def browser_edit(sid: int, data: dict = Body(...)):
        async with agent.browser.lock:
            site = need(db.get("browser_sites", sid), "browser site")
            changes = {}
            if "daily_pages" in data:
                changes["daily_pages"] = _browser_limit(data)
            if "paused" in data:
                paused = _bool01(data, "paused")
                # Pausing/resuming must never clear a verification incident.
                changes["state"] = "paused" if paused else ("needs_user" if site["state_reason"] else "ok")
            db.update("browser_sites", sid, **changes)
        return db.get("browser_sites", sid)

    @app.delete("/api/browser/sites/{sid}")
    async def browser_remove(sid: int):
        if agent.browser.visible:
            raise HTTPException(409, "请先关闭登录 / 验证窗口")
        async with agent.browser.lock:
            site = need(db.get("browser_sites", sid), "browser site")
            agent.browser.extension.remove_site(site)
            db.execute('DELETE FROM browser_waits WHERE domain=?', (site['domain'],))
            db.execute("DELETE FROM browser_loads WHERE site_id=?", (sid,))
            db.execute("DELETE FROM browser_sites WHERE id=?", (sid,))
        return {"ok": True}

    @app.post("/api/browser/sites/{sid}/window")
    async def browser_window(sid: int):
        site = need(db.get("browser_sites", sid), "browser site")
        # The extension in the user's own Edge (opening Edge if it is closed); the old Chrome login window otherwise.
        if not agent.browser.extension.status()['online'] and site['state'] != 'paused':
            await agent.browser.user_edge.ensure(site)
        if agent.browser.extension.status()['online']:
            if site['state'] == 'paused':
                raise HTTPException(400, '请先恢复网站')
            return {'extension': True, 'job': agent.browser.extension.enqueue('authorize', site)}
        try:
            await agent.browser.open_window(site)
        except Exception as exc:
            raise HTTPException(409, str(exc))
        return {"ok": True}

    @app.post("/api/browser/sites/{sid}/handled")
    async def browser_handled(sid: int):
        need(db.get("browser_sites", sid), "browser site")
        try:
            await agent.browser.handled(sid)
        except ValueError as exc:
            raise HTTPException(409, str(exc))
        return db.get("browser_sites", sid)

    # -- the user's servers (wisp/servers.py): only the user adds or changes them ----------------------------------
    def _server_view(s: dict) -> dict:
        last = db.one("SELECT ts, state, summary FROM server_checks WHERE server_id=? ORDER BY id DESC LIMIT 1",
                      (s["id"],))
        watched = db.one("SELECT COUNT(*) n FROM subscriptions WHERE event='server.changed' AND match_sender IN "
                         "('', '*', ?)", (s["name"].lower(),))["n"]
        return {**{k: v for k, v in s.items() if k not in ("baseline", "snapshot")}, "last": last,
                "watched_by_goals": watched, "alerts": json.loads(s["alerts"] or "[]"),
                "baseline_set": bool(s["baseline"])}

    def _server_fields(data: dict, old: dict | None = None) -> dict:
        merged = {**(old or {}), **{k: data[k] for k in ("name", "url", "ssh", "ssh_key", "services",
                                                          "interval_minutes", "security") if k in data}}
        merged["security"] = 1 if merged.get("security") and merged.get("ssh") else 0
        merged["services"] = ",".join(u.strip() for u in str(merged.get("services") or "").split(",") if u.strip())
        err = servers.validate_server(merged)
        if err:
            raise HTTPException(400, err)
        return {"name": merged["name"], "url": str(merged.get("url") or "").strip(),
                "ssh": str(merged.get("ssh") or "").strip(), "ssh_key": str(merged.get("ssh_key") or "").strip()[:500],
                "services": merged["services"], "interval_minutes": int(merged.get("interval_minutes") or 5),
                "security": merged["security"]}

    @app.get("/api/servers")
    def servers_list():
        return [_server_view(s) for s in db.all("SELECT * FROM servers ORDER BY id")]

    @app.post("/api/servers")
    def servers_add(data: dict = Body(...)):
        fields = _server_fields(data)
        if db.one("SELECT 1 FROM servers WHERE lower(name)=lower(?)", (fields["name"],)):
            raise HTTPException(400, f"a server named {fields['name']} already exists")
        sid = db.insert("servers", **fields, created=db.clock.now(), next_check=db.clock.now())
        db.log("settings", f"Added server “{fields['name']}”")
        agent.bus.publish("servers")
        return _server_view(db.get("servers", sid))

    @app.patch("/api/servers/{sid}")
    def servers_edit(sid: int, data: dict = Body(...)):
        s = need(db.get("servers", sid), "server")
        changes = _server_fields(data, s) if set(data) - {"enabled"} else {}
        if "enabled" in data:
            changes["enabled"] = _bool01(data, "enabled")
        if changes:
            db.update("servers", sid, **changes, next_check=db.clock.now())
        agent.bus.publish("servers")
        return _server_view(db.get("servers", sid))

    @app.delete("/api/servers/{sid}")
    def servers_delete(sid: int):
        s = need(db.get("servers", sid), "server")
        db.execute("DELETE FROM server_checks WHERE server_id=?", (sid,))
        db.execute("DELETE FROM servers WHERE id=?", (sid,))
        db.log("settings", f"Removed server “{s['name']}”")
        agent.bus.publish("servers")
        return {"ok": True}

    @app.post("/api/servers/{sid}/check")
    async def servers_check_now(sid: int):
        s = need(db.get("servers", sid), "server")
        await servers.check(db, s, manual=True)
        agent.bus.publish("servers")
        return _server_view(db.get("servers", sid))

    @app.post("/api/servers/{sid}/accept")
    def servers_accept(sid: int):
        """The user's word that the open security alerts were them: what the server looks like now becomes normal."""
        s = need(db.get("servers", sid), "server")
        servers.accept(db, s)
        agent.bus.publish("servers")
        return _server_view(db.get("servers", sid))

    @app.get("/api/servers/{sid}/checks")
    def servers_checks(sid: int, limit: int = 50):
        need(db.get("servers", sid), "server")
        return db.all("SELECT id, ts, state, summary FROM server_checks WHERE server_id=? ORDER BY id DESC LIMIT ?",
                      (sid, max(1, min(limit, 500))))

    # -- the job pool (wisp/career.py) --------------------------------------------------------------------------
    @app.get("/api/jobs")
    def jobs_list(status: str = ""):
        where = "WHERE status=?" if status else ""
        rows = db.all(f"SELECT * FROM jobs {where} ORDER BY id DESC LIMIT 500", (status,) if status else ())
        return {"jobs": rows, **career.summary(db)}

    @app.get("/api/jobs/{jid}/events")
    def jobs_events(jid: int):
        need(db.get("jobs", jid), "job")
        return db.all("SELECT * FROM job_events WHERE job_id=? ORDER BY id", (jid,))

    @app.patch("/api/jobs/{jid}")
    def jobs_edit(jid: int, data: dict = Body(...)):
        j = need(db.get("jobs", jid), "job")
        changes = {}
        if "status" in data:
            if data["status"] not in career.STATUSES:
                raise HTTPException(400, "status must be one of " + ", ".join(career.STATUSES))
            changes["status"] = data["status"]
        for f in ("reason", "notes"):
            if f in data:
                changes[f] = _str(data, f, max_len=1000) or ""
        if changes:
            db.update("jobs", jid, **changes, updated=db.clock.now())
            career.log(db, jid, "status" if "status" in changes else "note",
                       f"by you: {j['status']} → {changes.get('status', j['status'])}"
                       + (f" ({changes['reason']})" if changes.get("reason") else ""))
            agent.bus.publish("jobs")
        return db.get("jobs", jid)

    @app.get("/api/secrets")
    def secrets_list():
        return [{"name": s["name"], "host": s["host"], "surrogate": sentinel.surrogate(s["name"]),
                 "created": s["created"]} for s in db.all("SELECT * FROM secrets ORDER BY name")]

    @app.post("/api/secrets")
    def secrets_add(data: dict = Body(...)):
        name = _str(data, "name", required=True, max_len=64)
        value = _str(data, "value", required=True, max_len=4096)
        host = (_str(data, "host", max_len=253) or "").lower().rstrip(".")
        if not SECRET_NAME.match(name):
            raise HTTPException(400, "name may use letters, digits, dot, dash and underscore")
        if len(value) < 4:
            raise HTTPException(400, "secret value is too short")
        db.execute("INSERT INTO secrets (name, value, host, created) VALUES (?, ?, ?, ?) ON CONFLICT(name) DO "
                   "UPDATE SET value=excluded.value, host=excluded.host",
                   (name, value, host, db.clock.now()))
        db.log("settings", f"Stored credential “{name}” in secure storage")
        return secrets_list()

    @app.delete("/api/secrets/{name}")
    def secrets_delete(name: str):
        need(db.get("secrets", name, key="name"), "secret")
        db.execute("DELETE FROM secrets WHERE name=?", (name,))
        return secrets_list()

    # ---------------------------------------------------------------- activity
    @app.get("/api/brain-usage")
    def brain_usage(limit: int = 200):
        totals = db.all("SELECT brain, role, COUNT(*) calls, SUM(prompt_tokens) prompt_tokens, "
                        "SUM(completion_tokens) completion_tokens, SUM(escalated) escalations, "
                        "SUM(cached_tokens) cached_tokens "
                        "FROM brain_usage GROUP BY brain, role ORDER BY brain, role")
        recent = db.all("SELECT * FROM brain_usage ORDER BY id DESC LIMIT ?", (max(1, min(limit, 1000)),))
        return {"brain": agent.brain.name, "totals": totals, "recent": recent}

    @app.get("/api/activity")
    def activity(limit: int = 200):
        return db.all("SELECT * FROM activity ORDER BY id DESC LIMIT ?", (limit,))

    # ---------------------------------------------------------------- run traces (debugging)
    @app.get("/api/runs")
    def list_runs(limit: int = 40):
        return trace.runs(db, limit)

    @app.get("/api/runs/{run_id}")
    def get_run(run_id: str):
        detail = trace.run_detail(db, run_id, cfg.max_steps)
        if not detail:
            raise HTTPException(404, "no such run")
        return detail

    @app.get("/api/workflows/{wid}/trace")
    def workflow_trace(wid: int):
        detail = trace.workflow_trace(db, wid)
        if not detail:
            raise HTTPException(404, "no such workflow")
        return detail

    # ---------------------------------------------------------------- goals
    @app.get("/api/goals")
    def goals():
        rows = db.all("SELECT * FROM goals ORDER BY position, id")
        tasks = [{**t, "when": task_when(db, t)} for t in db.all("SELECT * FROM tasks WHERE goal_id IS NOT NULL")]
        by_parent: dict[Any, list] = {}
        for r in rows:
            by_parent.setdefault(r["parent_id"], []).append(r)

        def tree(g):
            kids = [tree(k) for k in by_parent.get(g["id"], [])]
            done = sum(1 for k in kids if k["status"] == "done")
            return {**g, "children": kids, "progress": (done / len(kids)) if kids else (1.0 if g["status"] == "done" else 0.0),
                    "tasks": [t for t in tasks if t["goal_id"] == g["id"]]}

        def top(g):
            out = tree(g)
            # The newest entries, and how many there are in all: a goal that has run for weeks says "20 of 143"
            # and can load the rest (/api/goals/{gid}/log), instead of looking like 20 is everything.
            out["log"] = db.all("SELECT * FROM goal_log WHERE goal_id=? ORDER BY id DESC LIMIT ?",
                                (g["id"], GOAL_LOG_PAGE))
            out["log_total"] = db.one("SELECT COUNT(*) n FROM goal_log WHERE goal_id=?", (g["id"],))["n"]
            out["runs"] = db.all("SELECT * FROM goal_runs WHERE goal_id=? ORDER BY id DESC LIMIT 5", (g["id"],))
            out["runs_total"] = db.one("SELECT COUNT(*) n FROM goal_runs WHERE goal_id=?", (g["id"],))["n"]
            out["running"] = scheduler.goals.is_running(g["id"])
            if g["ongoing"]:
                out["week_wakes"], out["week_tokens"] = scheduler.goals.window_use(g)
            out["subscriptions"] = db.all("SELECT * FROM subscriptions WHERE owner_kind='goal' AND owner_id=? "
                                          "ORDER BY id", (g["id"],))
            return out
        return [top(g) for g in by_parent.get(None, [])]

    @app.get("/api/goals/{gid}/log")
    def goal_log_page(gid: int, before: int | None = None, limit: int = 100):
        """Older progress-log entries, newest first: the ones with id < before."""
        need(db.get("goals", gid), "goal")
        limit = max(1, min(int(limit), 500))
        rows = db.all("SELECT * FROM goal_log WHERE goal_id=? AND id<? ORDER BY id DESC LIMIT ?",
                      (gid, before if before is not None else 2 ** 62, limit))
        left = db.one("SELECT COUNT(*) n FROM goal_log WHERE goal_id=? AND id<?",
                      (gid, rows[-1]["id"] if rows else 0))["n"] if rows else 0
        return {"entries": rows, "older": left}

    @app.get("/api/goals/{gid}/runs")
    def goal_runs_page(gid: int, before: int | None = None, limit: int = 50):
        """Every wake-up of the goal, newest first, with its run_id (open it on the Runs page)."""
        need(db.get("goals", gid), "goal")
        limit = max(1, min(int(limit), 200))
        rows = db.all("SELECT * FROM goal_runs WHERE goal_id=? AND id<? ORDER BY id DESC LIMIT ?",
                      (gid, before if before is not None else 2 ** 62, limit))
        left = db.one("SELECT COUNT(*) n FROM goal_runs WHERE goal_id=? AND id<?",
                      (gid, rows[-1]["id"]))["n"] if rows else 0
        return {"runs": rows, "older": left}

    def check_parent(gid: int | None, parent_id: int | None) -> None:
        if parent_id is None:
            return
        need(db.get("goals", parent_id), "parent goal")
        seen, p = set(), parent_id
        while p is not None and p not in seen:
            if p == gid:
                raise HTTPException(400, "that would make a goal its own ancestor")
            seen.add(p)
            p = (db.get("goals", p) or {}).get("parent_id")

    @app.post("/api/goals")
    def add_goal(data: dict = Body(...)):
        title = _str(data, "title", required=True, max_len=200)
        steps = data.get("steps") or []
        if not isinstance(steps, list) or not all(isinstance(x, str) and x.strip() for x in steps) or len(steps) > 30:
            raise HTTPException(400, "steps must be a list of up to 30 non-empty strings")
        parent = _int(data, "parent_id", 1, 2**62)
        check_parent(None, parent)
        gid = create_goal(db, title, [x.strip()[:200] for x in steps], _str(data, "category", max_len=40) or "Personal",
                          parent, _str(data, "notes", max_len=2000) or "", bool(_bool01(data, "ongoing")))
        bus.publish("goals")
        return db.get("goals", gid)

    @app.patch("/api/goals/{gid}")
    def edit_goal(gid: int, data: dict = Body(...)):
        current = need(db.get("goals", gid), "goal")
        changes = {"title": _str(data, "title", max_len=200, min_len=1), "notes": _str(data, "notes", max_len=2000),
                   "category": _str(data, "category", max_len=40, min_len=1), "status": _str(data, "status", max_len=10),
                   "position": _int(data, "position", 0, 10000)}
        changes = {k: v for k, v in changes.items() if v is not None}
        if "parent_id" in data:
            parent = _int(data, "parent_id", 1, 2**62)
            check_parent(gid, parent)
            changes["parent_id"] = parent
        if "status" in changes:
            if changes["status"] not in ("active", "done"):
                raise HTTPException(400, "bad status")
            changes["completed"] = db.clock.now() if changes["status"] == "done" else None
            if changes["status"] == "done":
                changes.update(run_state="done", next_wake_at=None)
            elif current["run_state"] == "done":
                changes["run_state"] = "active"
        # Goal Runner controls. These come from the user, never from the model, so they don't go via Sentinel.
        autopilot = _bool01(data, "autopilot")
        if autopilot is not None:
            if current["parent_id"] is not None:
                raise HTTPException(400, "autopilot applies to top-level goals")
            changes["autopilot"] = autopilot
            if autopilot and not current["next_wake_at"]:
                changes["next_wake_at"] = db.clock.now()
        ongoing = _bool01(data, "ongoing")
        if ongoing is not None:
            if current["parent_id"] is not None:
                raise HTTPException(400, "only a top-level goal can be ongoing")
            changes["ongoing"] = ongoing
        for key, hi in (("budget_wakes", 1000), ("budget_tokens", 10**9)):
            v = _int(data, key, 0 if key == "budget_tokens" else 1, hi)
            if v is not None:
                changes[key] = v
        run_state = _str(data, "run_state", max_len=12)
        if run_state is not None:
            if run_state != "active":
                raise HTTPException(400, "you can only set run_state back to active")
            changes.update(run_state="active", blockers="", next_wake_at=db.clock.now())
        db.update("goals", gid, **changes)
        if "autopilot" in changes or "run_state" in changes:
            db.log("settings", f"Goal #{gid}: " + ", ".join(f"{k}={changes[k]}" for k in ("autopilot", "run_state")
                                                          if k in changes))
        bus.publish("goals")
        return db.get("goals", gid)

    @app.post("/api/goals/{gid}/wake")
    def wake_goal(gid: int):
        g = need(db.get("goals", gid), "goal")
        if g["parent_id"] is not None or g["status"] != "active":
            raise HTTPException(400, "only active top-level goals can be woken")
        db.update("goals", gid, next_wake_at=db.clock.now(), **({"run_state": "active", "blockers": ""}
                                                                 if g["run_state"] != "active" else {}))
        bus.publish("goals")
        return db.get("goals", gid)

    def subscribe(kind: str, owner_id: int, data: dict) -> dict:
        sender = _str(data, "sender", max_len=200) or ""
        keywords = data.get("keywords") or []
        if isinstance(keywords, str):
            keywords = [k for k in keywords.split(",") if k.strip()]
        if not isinstance(keywords, list) or not all(isinstance(k, str) for k in keywords) or len(keywords) > 10:
            raise HTTPException(400, "keywords must be up to 10 strings")
        sid = add_subscription(db, kind, owner_id, sender, keywords, _int(data, "debounce_minutes", 1, 1440))
        db.log("settings", f"You subscribed {kind} #{owner_id} to new email"
               + (f" from {sender}" if sender else "") + (f" mentioning {', '.join(keywords)}" if keywords else ""))
        bus.publish("goals" if kind == "goal" else "tasks")
        return db.get("subscriptions", sid)

    @app.post("/api/goals/{gid}/subscriptions")
    def goal_subscribe(gid: int, data: dict = Body(default={})):
        g = need(db.get("goals", gid), "goal")
        if g["parent_id"] is not None:
            raise HTTPException(400, "only top-level goals can subscribe")
        return subscribe("goal", gid, data)

    @app.post("/api/tasks/{tid}/subscriptions")
    def task_subscribe(tid: int, data: dict = Body(default={})):
        need(db.get("tasks", tid), "task")
        return subscribe("task", tid, data)

    @app.delete("/api/subscriptions/{sid}")
    def unsubscribe(sid: int):
        sub = need(db.get("subscriptions", sid), "subscription")
        db.execute("DELETE FROM subscriptions WHERE id=?", (sid,))
        bus.publish("goals" if sub["owner_kind"] == "goal" else "tasks")
        return {"ok": True}

    @app.post("/api/goals/{gid}/reviewed")
    def review_goal(gid: int, data: dict = Body(default={})):
        """You read the outside-content entries and vouch for them: they stop being labelled untrusted."""
        need(db.get("goals", gid), "goal")
        log_id = _int(data, "log_id", 1, 2**62)
        if log_id is not None:
            need(db.one("SELECT id FROM goal_log WHERE id=? AND goal_id=?", (log_id, gid)), "log entry")
            db.execute("UPDATE goal_log SET untrusted=0 WHERE id=?", (log_id,))
        else:
            db.execute("UPDATE goal_log SET untrusted=0 WHERE goal_id=?", (gid,))
            db.update("goals", gid, state_untrusted=0)
        db.log("settings", f"You reviewed goal #{gid}'s " + (f"log entry #{log_id}" if log_id else "state and log"))
        bus.publish("goals")
        return {"ok": True}

    @app.delete("/api/goals/{gid}")
    async def delete_goal(gid: int):  # async: cancelling a running goal must happen on the event loop
        need(db.get("goals", gid), "goal")
        ids, frontier = {gid}, [gid]
        while frontier:
            kids = [r["id"] for r in db.all(f"SELECT id FROM goals WHERE parent_id IN ({','.join('?' * len(frontier))})", frontier)
                    if r["id"] not in ids]
            ids.update(kids)
            frontier = kids
        ids = sorted(ids)
        marks = ",".join("?" * len(ids))
        for i in ids:
            scheduler.goals.cancel(i)
        db.execute(f"DELETE FROM goals WHERE id IN ({marks})", ids)
        db.execute(f"DELETE FROM goal_log WHERE goal_id IN ({marks})", ids)
        db.execute(f"DELETE FROM goal_runs WHERE goal_id IN ({marks})", ids)
        db.execute(f"DELETE FROM subscriptions WHERE owner_kind='goal' AND owner_id IN ({marks})", ids)
        task_ids = [r["id"] for r in db.all(f"SELECT id FROM tasks WHERE goal_id IN ({marks})", ids)]
        sentinel.forget_owner(goal_ids=ids, task_ids=task_ids)
        for t in task_ids:
            scheduler.cancel(t)
            db.execute("DELETE FROM subscriptions WHERE owner_kind='task' AND owner_id=?", (t,))
        # A check-in for a goal that no longer exists is pointless: remove linked background tasks too.
        db.execute(f"DELETE FROM tasks WHERE goal_id IN ({marks})", ids)
        bus.publish("tasks")
        bus.publish("goals")
        return {"deleted": ids}

    @app.post("/api/goals/{gid}/discuss")
    async def discuss_goal(gid: int):
        g = need(db.get("goals", gid), "goal")
        tid = db.insert("threads", title=f"Goal: {g['title']}"[:80], kind="side", created=db.clock.now())
        bus.publish("threads")
        await agent.send(tid, f"Let's talk about my goal “{g['title']}” (goal #{gid}). Review progress on goal #{gid}.")
        return db.get("threads", tid)

    # ---------------------------------------------------------------- one-time reminders
    @app.get("/api/reminders")
    def list_reminders():
        from . import reminders
        return [{**r, "when": reminders.describe(db, r)} for r in reminders.pending(db)]

    @app.delete("/api/reminders/{rid}")
    def cancel_reminder(rid: int):
        from . import reminders
        row = db.get("reminders", rid)
        if not reminders.cancel(db, rid):
            raise HTTPException(404, "no such pending reminder")
        note_removed(db, "reminder", row["text"])
        bus.publish("reminders")
        return {"ok": True}

    # ---------------------------------------------------------------- tasks (upcoming)
    @app.get("/api/tasks")
    def tasks():
        rows = db.all("SELECT * FROM tasks ORDER BY next_run")
        for t in rows:
            t["running"] = scheduler.is_running(t["id"])
            t["when"] = task_when(db, t)
            t["runs"] = db.all("SELECT * FROM task_runs WHERE task_id=? ORDER BY id DESC LIMIT 5", (t["id"],))
            t["subscriptions"] = db.all("SELECT * FROM subscriptions WHERE owner_kind='task' AND owner_id=?", (t["id"],))
        return rows

    @app.post("/api/tasks")
    def add_task(data: dict = Body(...)):
        title = _str(data, "title", required=True, max_len=120)
        instruction = _str(data, "instruction", required=True, max_len=2000)
        every = _int(data, "interval_minutes", 1, 525600, required=True)
        goal_id = _int(data, "goal_id", 1, 2**62)
        if goal_id is not None:
            need(db.get("goals", goal_id), "goal")
        tid = create_task(db, title, instruction, every, goal_id)
        bus.publish("tasks")
        return db.get("tasks", tid)

    @app.patch("/api/tasks/{tid}")
    def edit_task(tid: int, data: dict = Body(...)):
        need(db.get("tasks", tid), "task")
        changes = {"title": _str(data, "title", max_len=120, min_len=1),
                   "instruction": _str(data, "instruction", max_len=2000, min_len=1),
                   "interval_minutes": _int(data, "interval_minutes", 1, 525600), "enabled": _bool01(data, "enabled"),
                   "ask_first": _bool01(data, "ask_first")}
        if changes["interval_minutes"] is not None:  # an interval set by hand replaces fixed clock times
            changes.update(repeat="", times="")
        db.update("tasks", tid, **{k: v for k, v in changes.items() if v is not None})
        bus.publish("tasks")
        return db.get("tasks", tid)

    @app.delete("/api/tasks/{tid}")
    async def delete_task(tid: int):
        note_removed(db, "task", need(db.get("tasks", tid), "task")["title"])
        scheduler.cancel(tid)
        db.execute("DELETE FROM tasks WHERE id=?", (tid,))
        db.execute("DELETE FROM subscriptions WHERE owner_kind='task' AND owner_id=?", (tid,))
        sentinel.forget_owner(task_ids=[tid])
        bus.publish("tasks")
        return {"ok": True}

    @app.post("/api/tasks/{tid}/run")
    async def run_task_now(tid: int):
        need(db.get("tasks", tid), "task")
        if scheduler.is_running(tid):
            raise HTTPException(409, "this task is already running")
        job = asyncio.create_task(scheduler.run_task(tid))
        done, _ = await asyncio.wait({job}, timeout=cfg.run_now_wait)
        if not done:  # e.g. waiting for your approval: don't hold the HTTP request hostage
            return JSONResponse({"status": "running", "task_id": tid}, status_code=202)
        return job.result()

    @app.post("/api/tasks/{tid}/skip")
    def skip_task(tid: int):
        need(db.get("tasks", tid), "task")
        return scheduler.skip(tid)

    @app.post("/api/tasks/{tid}/stop")
    async def stop_task(tid: int):
        need(db.get("tasks", tid), "task")
        return {"stopped": await scheduler.stop_task(tid)}

    # ---------------------------------------------------------------- ideas
    @app.get("/api/ideas")
    def ideas_list(status: str = "new"):
        if status == "new":
            ideas.generate(db)
        return db.all("SELECT * FROM ideas WHERE status=? ORDER BY id DESC", (status,))

    @app.post("/api/ideas/refresh")
    def ideas_refresh():
        ids = ideas.generate(db)
        bus.publish("ideas")
        return {"added": len(ids)}

    @app.post("/api/ideas/{iid}/start")
    async def idea_start(iid: int):
        idea = need(db.get("ideas", iid), "idea")
        db.update("ideas", iid, status="started")
        bus.publish("ideas")
        return await agent.send(db.main_thread_id, idea["prompt"])

    @app.post("/api/ideas/{iid}/dismiss")
    def idea_dismiss(iid: int, data: dict = Body(default={})):
        need(db.get("ideas", iid), "idea")
        db.update("ideas", iid, status="dismissed", feedback=_str(data, "feedback", max_len=500))
        bus.publish("ideas")
        return {"ok": True}

    # ---------------------------------------------------------------- feed
    def feed_payload():
        feed.generate(db)
        return {"prompt": db.profile()["feed_prompt"], "cards": feed.listing(db)}

    @app.get("/api/feed")
    def feed_get():
        return feed_payload()

    @app.post("/api/feed/generate")
    def feed_generate():
        ideas.generate(db)
        out = feed_payload()
        bus.publish("feed")
        return out

    @app.put("/api/feed/prompt")
    def feed_prompt(data: dict = Body(...)):
        db.update("profile", 1, feed_prompt=_str(data, "prompt", required=True, min_len=1, max_len=500))
        out = feed_payload()
        bus.publish("feed")
        return out

    @app.post("/api/feed/{cid}/react")
    def feed_react(cid: int, data: dict = Body(default={})):
        card = need(db.get("feed", cid), "card")
        db.update("feed", cid, reaction=_bool01(data, "reaction") or 0)
        habits.record(db, "reaction", card["title"], "liked" if _bool01(data, "reaction") else "unliked", f"feed:{cid}")
        return db.get("feed", cid)

    @app.post("/api/feed/{cid}/dismiss")
    def feed_dismiss(cid: int):
        card = need(db.get("feed", cid), "card")
        db.update("feed", cid, status="dismissed")
        habits.record(db, "reaction", card["title"], "hidden", f"feed:{cid}")
        bus.publish("feed")
        return {"ok": True}

    # ---------------------------------------------------------------- habit learning
    @app.post("/api/feedback")
    def feedback(data: dict = Body(...)):
        """👍 / 👎 / 'don't send this kind again' on a proactive message (the user's own click)."""
        m = need(db.get("messages", data.get("message_id") if isinstance(data.get("message_id"), int) else -1), "message")
        value = data.get("value")
        if m["kind"] != "proactive" or value not in ("up", "down", "mute"):
            raise HTTPException(400, "feedback is up, down or mute on a proactive message")
        title = (m.get("meta") or {}).get("task_title") or "proactive message"
        habits.record(db, "feedback", title, {"up": "useful", "down": "not useful", "mute": "don't send this kind again"}[value],
                      f"msg:{m['id']}")
        if value == "mute":
            habits.mute_source(db, title)  # the click is the confirmation
        db.update("messages", m["id"], meta={**(m.get("meta") or {}), "feedback": value})
        return {"ok": True}

    def lesson(r: dict) -> dict:
        """Without `asked`: the copy of the user's words that finds the lesson again is not for showing."""
        return {k: v for k, v in r.items() if k != "asked"}

    @app.get("/api/experiences")
    def list_experiences():
        """The assistant's own lessons (Reflexion-style), newest first; retired ones carry the reason."""
        return [lesson(r) for r in db.all("SELECT * FROM experiences ORDER BY status='active' DESC, "
                                          "status='candidate' DESC, id DESC LIMIT 200")]

    @app.delete("/api/experiences/{eid}")
    def retire_experience(eid: int):
        row = db.get("experiences", eid)
        if row is None:
            raise HTTPException(404, "no such lesson")
        if row["status"] in experience.LIVE:
            experience.retire(db, row, experience.REMOVED)
        return lesson(db.get("experiences", eid))

    @app.post("/api/experiences/{eid}/restore")
    def restore_experience(eid: int):
        """Undo a retirement: the lesson goes back to where it was (on trial, or active)."""
        row = db.get("experiences", eid)
        if row is None:
            raise HTTPException(404, "no such lesson")
        if row["status"] == "retired":
            experience.restore(db, row, by_user=True)
        return lesson(db.get("experiences", eid))

    @app.get("/api/habits")
    def list_habits():
        return db.all("SELECT * FROM habits WHERE status IN ('proposed','active') ORDER BY id DESC")

    @app.post("/api/habits/{hid}")
    def decide_habit(hid: int, data: dict = Body(...)):
        if not isinstance(data.get("confirm"), bool):
            raise HTTPException(400, "confirm must be true/false")
        try:
            row = habits.decide(db, hid, data["confirm"])
        except KeyError:
            raise HTTPException(404, "habit not found")
        db.log("settings", f"{'Confirmed' if data['confirm'] else 'Rejected'} a learned habit")
        bus.publish("habits")
        return row

    @app.delete("/api/habits/{hid}")
    def delete_habit(hid: int):
        need(db.get("habits", hid), "habit")
        db.update("habits", hid, status="deleted", decided=db.clock.now())  # kept, so it isn't proposed again
        bus.publish("habits")
        return {"ok": True}

    @app.post("/api/habits/reflect")
    async def reflect_now():
        ids = await habits.reflect(agent)
        return {"proposed": len(ids)}

    @app.post("/api/feed/{cid}/discuss")
    def feed_discuss(cid: int):
        c = need(db.get("feed", cid), "card")
        # The card body can come from outside content (a background run summary), so the new chat starts
        # marked exactly like the main thread after a proactive post: tainted and untrusted.
        tid = db.insert("threads", title=c["title"][:80] or "Discuss", kind="side", tainted=c["untrusted"],
                        untrusted=c["untrusted"], created=db.clock.now())
        agent.post_message(tid, "agent", "text", f"**{c['title']}**\n\n{c['body']}", untrusted=bool(c["untrusted"]))
        bus.publish("threads")
        return db.get("threads", tid)

    @app.post("/api/feed/{cid}/start")
    async def feed_start(cid: int):
        c = need(db.get("feed", cid), "card")
        if c["kind"] != "idea":
            raise HTTPException(400, "only idea cards can be started")
        db.update("feed", cid, status="dismissed")
        idea_id = int(c["source_key"].split(":")[1])
        if db.get("ideas", idea_id):
            db.update("ideas", idea_id, status="started")
        bus.publish("feed")
        return await agent.send(db.main_thread_id, c["prompt"])

    # ---------------------------------------------------------------- spaces
    @app.get("/api/spaces")
    def spaces_list():
        return db.all("SELECT * FROM spaces ORDER BY id")

    @app.post("/api/spaces")
    def space_create(data: dict = Body(...)):
        sid = db.insert("spaces", name=_str(data, "name", required=True, min_len=1, max_len=60),
                        instructions=_str(data, "instructions", max_len=4000) or "", created=db.clock.now())
        tid = db.insert("threads", title=db.get("spaces", sid)["name"], kind="side", space_id=sid,
                        created=db.clock.now())
        bus.publish("threads")
        return {**db.get("spaces", sid), "thread_id": tid}

    @app.patch("/api/spaces/{sid}")
    def space_edit(sid: int, data: dict = Body(...)):
        need(db.get("spaces", sid), "space")
        changes = {"name": _str(data, "name", min_len=1, max_len=60),
                   "instructions": _str(data, "instructions", max_len=4000)}
        db.update("spaces", sid, **{k: v for k, v in changes.items() if v is not None})
        bus.publish("threads")
        return db.get("spaces", sid)

    @app.delete("/api/spaces/{sid}")
    def space_delete(sid: int):
        need(db.get("spaces", sid), "space")
        db.execute("UPDATE threads SET archived=1 WHERE space_id=?", (sid,))
        db.execute("DELETE FROM spaces WHERE id=?", (sid,))
        bus.publish("threads")
        return {"ok": True}

    # ---------------------------------------------------------------- library: artifacts, files, memory
    @app.get("/api/artifacts")
    def artifacts():
        return db.all("SELECT id, title, kind, thread_id, created, updated FROM artifacts ORDER BY updated DESC")

    @app.get("/api/artifacts/{aid}")
    def artifact(aid: int):
        return need(db.get("artifacts", aid), "artifact")

    @app.get("/a/{aid}", response_class=HTMLResponse)
    def artifact_page(aid: int):
        a = need(db.get("artifacts", aid), "artifact")
        content = a["content"] if a["kind"] == "html" else f"<pre style='white-space:pre-wrap;font:15px system-ui;margin:20px'>{_esc(a['content'])}</pre>"
        # Artifacts are untrusted code: serve them sandboxed, with no network access.
        return HTMLResponse(content, headers={"Content-Security-Policy": ARTIFACT_CSP,
                                              "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer"})

    @app.delete("/api/artifacts/{aid}")
    def artifact_delete(aid: int):
        need(db.get("artifacts", aid), "artifact")
        db.execute("DELETE FROM artifacts WHERE id=?", (aid,))
        return {"ok": True}

    @app.get("/api/files")
    def files():
        return workspace_listing(cfg.workspace)

    @app.get("/api/files/{path:path}")
    def file_get(path: str):
        base = (cfg.workspace / "files").resolve()
        p = (base / path).resolve()
        if base not in p.parents or not p.is_file():
            raise HTTPException(404, "file not found")
        # Agent-written files are untrusted: always a download, never rendered on our origin.
        return FileResponse(p, filename=p.name, content_disposition_type="attachment", headers={
            "X-Content-Type-Options": "nosniff", "Content-Security-Policy": "sandbox; default-src 'none'"})

    @app.get("/api/memory")
    def memory_list():
        d = cfg.workspace / "memory"
        return [{"name": p.name, "size": p.stat().st_size} for p in sorted(d.glob("*.md"))]

    @app.get("/api/memory/{name}")
    def memory_get(name: str):
        if not MEMORY_NAME.match(name):
            raise HTTPException(400, "bad name")
        p = cfg.workspace / "memory" / name
        return {"name": name, "content": p.read_text(encoding="utf-8") if p.exists() else ""}

    @app.put("/api/memory/{name}")
    def memory_put(name: str, data: dict = Body(...)):
        if not MEMORY_NAME.match(name):
            raise HTTPException(400, "bad name")
        content = data.get("content", "")
        if not isinstance(content, str) or len(content) > 200_000:
            raise HTTPException(400, "content must be a string (max 200k chars)")
        if name == "user.md":  # the user's own edit is the truth for their memories (wisp/memory/store.py)
            db.memories.reconcile(content)
        else:
            (cfg.workspace / "memory" / name).write_text(content, encoding="utf-8")
        db.log("memory", f"You edited memory file {name}")
        return memory_get(name)

    # Long-term memory, structured (wisp/memory): what Wise believes about the user, where each came from, what
    # waits for the user's OK, and what the write gate blocked.
    @app.get("/api/memories")
    def memories(status: str = "active"):
        if status not in ("active", "candidate", "archived", "superseded"):
            raise HTTPException(400, "bad status")
        rows = db.memories.list(status)
        titles = {t["id"]: t["title"] for t in db.all("SELECT id, title FROM threads")}
        return [dict(r, source_title=titles.get(r["source_thread"], "")) for r in reversed(rows)]

    @app.get("/api/memories/stats")
    def memories_stats():
        return db.memories.stats()

    @app.get("/api/memories/{mid}/events")
    def memory_events(mid: int):
        return db.memories.events(memory_id=mid)

    @app.post("/api/memories/{mid}/confirm")
    def memory_confirm(mid: int):
        if not db.memories.confirm(mid):
            raise HTTPException(404, "no memory waiting with that id")
        db.memories.export()
        db.log("memory", f"You confirmed memory m{mid}")
        return {"ok": True}

    @app.delete("/api/memories/{mid}")
    def memory_delete(mid: int):
        if not db.memories.delete(mid):
            raise HTTPException(404, "no such memory")
        db.log("memory", f"You deleted memory m{mid}")
        return {"ok": True}

    # ---------------------------------------------------------------- dev helpers (demo)
    @app.post("/api/dev/incoming-mail")
    def incoming_mail(data: dict = Body(default={})):
        zh = db.profile().get("language") == "zh"
        mid = connectors.mail_receive(db, _str(data, "sender", max_len=200) or "friend@example.com",
                                      _str(data, "subject", max_len=300) or ("周五还约吗？" if zh else "Are we still on for Friday?"),
                                      _str(data, "body", max_len=20000) or ("周五的晚饭还照常吗？告诉我一声！" if zh else
                                                                            "Let me know if Friday dinner still works!"))
        return db.get("mail", mid)

    @app.get("/api/demo")
    def demo_state():
        return connectors.demo_counts(db)

    @app.post("/api/demo/clear")
    def clear_demo():
        counts = connectors.clear_demo(db)
        ideas.generate(db)  # suggestions built on demo mail/events go away
        feed.generate(db)
        db.log("settings", f"Cleared demo data ({counts['mail']} emails, {counts['calendar']} events)")
        for topic in ("ideas", "feed", "todos"):
            bus.publish(topic)
        return counts

    # ---------------------------------------------------------------- live events
    @app.get("/api/events")
    async def events(request: Request):
        q = bus.subscribe()

        async def stream():
            try:
                yield "retry: 2000\n\n"
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        ev = await asyncio.wait_for(q.get(), timeout=15)
                        yield f"data: {json.dumps(ev, ensure_ascii=False, default=str)}\n\n"
                    except asyncio.TimeoutError:
                        yield ": ping\n\n"
            finally:
                bus.unsubscribe(q)

        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    # ---------------------------------------------------------------- web client
    if WEB.exists():
        app.mount("/static", StaticFiles(directory=WEB), name="static")

        @app.get("/pet.html", response_class=HTMLResponse)
        def pet():
            return FileResponse(WEB / "pet.html", headers={"Cache-Control": "no-cache"})

        @app.get("/todo.html", response_class=HTMLResponse)
        def todo_board():
            return FileResponse(WEB / "todo.html", headers={"Cache-Control": "no-cache"})

        @app.get("/", response_class=HTMLResponse)
        def index():
            return FileResponse(WEB / "index.html")

    return app


def _esc(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


GOAL_PROMPT = ("Set this up as a goal with steps and turn autopilot on for it. If it is a watch with no natural end "
               "(keep an eye on something, tell me when it changes), make it ongoing. Then tell me what you set up.\n\n{text}")


def send_goal(text: str, base: str = "http://127.0.0.1:8765", client=None, wait: float = 300,
              poll: float = 1.0) -> str:
    """`wisp goal "…"`: hand one sentence to the running Wisp, in the main chat, as the user's own request. The model
    creates the goal and turns autopilot on; both go through the Sentinel (approval cards appear in the app)."""
    import httpx

    import time

    http = client or httpx.Client(base_url=base, headers={"X-Wisp": "1"}, timeout=60)
    threads = http.get("/api/state").raise_for_status().json()["threads"]
    main_tid = next(t["id"] for t in threads if t["kind"] == "main")
    before = max((m["id"] for m in http.get(f"/api/threads/{main_tid}/messages").raise_for_status().json()), default=0)
    http.post(f"/api/threads/{main_tid}/messages", json={"text": GOAL_PROMPT.format(text=text.strip())}).raise_for_status()
    # The run goes on after the POST returns: wait for this request's own reply (or an approval card), not
    # whatever the chat said last.
    end = time.monotonic() + wait
    while True:
        new = [m for m in http.get(f"/api/threads/{main_tid}/messages").raise_for_status().json()
               if m["id"] > before and m["role"] == "agent"]
        running = main_tid in http.get("/api/state").raise_for_status().json().get("running", [])
        cards = [m for m in new if m["kind"] == "approval"]
        if cards and running:
            return "Waiting for your OK in the Wisp app: " + cards[-1]["content"]
        if not running or time.monotonic() > end:
            break
        time.sleep(poll)
    said = [m for m in new if m["kind"] in ("text", "notice")]
    if said:
        return said[-1]["content"]
    return "(sent; still working, open the app to see the reply)" if running else "(sent; no reply recorded)"


def main(argv: list[str] | None = None) -> None:  # `uv run wisp` / `python -m wisp`
    import argparse
    import sys

    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["goal"]:  # `wisp goal "持续关注半导体板块，有大事告诉我"`
        ap = argparse.ArgumentParser(prog="wisp goal", description="Give the running Wisp a goal to work on")
        ap.add_argument("text", nargs="+")
        ap.add_argument("--port", type=int, default=8765)
        args = ap.parse_args(argv[1:])
        sys.stdout.reconfigure(errors="replace")  # a Chinese reply on a console that can't show every character
        print(send_goal(" ".join(args.text), f"http://127.0.0.1:{args.port}"))
        return
    import uvicorn

    ap = argparse.ArgumentParser(description='Run the Wisp personal agent (or: wisp goal "...")')
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    args = ap.parse_args(argv)
    import os
    os.environ["WISP_BASE"] = f"http://127.0.0.1:{args.port}"  # where Wise's own Edge finds this server
    uvicorn.run(create_app(), host=args.host, port=args.port)
