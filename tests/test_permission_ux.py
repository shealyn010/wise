"""Approvals say who asks and what each choice covers; quiet background work is visible; leftovers are cleaned."""
import asyncio

from conftest import Stack
from wisp import mailsync, proactive
from wisp.app import create_app
from wisp.sentinel import Action
from wisp.tools import create_task


def egress(task_id=None, url="https://portwatch-vi.xyz/data/tracker.json"):
    return Action("web", "fetch", "egress", target=url, purpose=f"GET {url}", tainted=True, task_id=task_id,
                  http_method="GET")


async def test_task_approval_names_the_task_and_explains_why(cfg):
    s = Stack(cfg)
    tid = create_task(s.db, "PortWatch VI 突破监听", "watch", 180)
    d = s.sentinel.evaluate(egress(tid))
    assert d.verdict == "ask" and "background task" in d.reason and "task" in d.options
    ap = s.sentinel.create_approval(egress(tid), d, None)
    assert ap["source"] == "PortWatch VI 突破监听"
    chat = s.sentinel.evaluate(egress())
    assert "conversation" in chat.reason  # the chat keeps its own wording


async def test_allowing_for_the_task_covers_the_site_on_later_runs_but_nothing_else(cfg):
    s = Stack(cfg)
    tid = create_task(s.db, "Watch", "watch", 180)
    ap = s.sentinel.create_approval(egress(tid), s.sentinel.evaluate(egress(tid)), None)
    s.sentinel.decide(ap["id"], True, "task")
    assert s.sentinel.evaluate(egress(tid, "https://portwatch-vi.xyz/data/projects.json")).verdict == "allow"
    assert s.sentinel.evaluate(egress(tid, "https://api.github.com/x")).verdict == "ask"  # another site still asks
    other = create_task(s.db, "Other", "x", 60)
    assert s.sentinel.evaluate(egress(other)).verdict == "ask"  # another task still asks
    assert s.sentinel.evaluate(egress()).verdict == "ask"  # and so does the chat


def test_recent_activity_shows_quiet_runs_and_checkins(cfg):
    s = Stack(cfg)
    tid = create_task(s.db, "PortWatch VI 突破监听", "watch", 180)
    s.db.insert("task_runs", task_id=tid, started=10, finished=11, status="done", surfaced=0,
                summary="NOTHING NEW — progress still 91.3%")
    s.db.log("checkin", "Checked in on what changed")
    items = proactive.recent_activity(s.db)
    kinds = {i["kind"] for i in items}
    assert {"task", "checkin"} <= kinds
    run = next(i for i in items if i["kind"] == "task")
    assert run["title"] == "PortWatch VI 突破监听" and run["detail"] == "nothing worth telling you: progress still 91.3%"


def test_startup_marks_runs_cut_off_by_a_restart(cfg):
    app = create_app(cfg)
    db = app.state.db
    tid = create_task(db, "Watch", "watch", 60)
    rid = db.insert("task_runs", task_id=tid, started=1)
    assert db.get("task_runs", rid)["status"] == "running"
    cfg2 = cfg
    db2 = create_app(cfg2).state.db  # restart
    row = db2.get("task_runs", rid)
    assert row["status"] == "stopped" and row["summary"].startswith("Interrupted")


async def test_dropped_idle_connection_reconnects_quietly(cfg, monkeypatch):
    s = Stack(cfg)
    sleeps = []

    async def sleep(n):
        sleeps.append(n)
        if len(sleeps) >= 3:
            raise asyncio.CancelledError

    monkeypatch.setattr(mailsync.asyncio, "sleep", sleep)

    class Dropping:
        supports_idle = True

        def uidvalidity(self):
            raise mailsync.imaplib.IMAP4.abort("socket error: EOF")

        def disconnect(self):
            pass

    sync = mailsync.MailSync(s.db, type("S", (), {"data": {}, "save": lambda self: None})(), Dropping(), "me@qq.com")
    try:
        await sync.run()
    except asyncio.CancelledError:
        pass
    logs = s.db.all("SELECT summary FROM activity WHERE kind='channel_error'")
    assert sleeps[:2] == [mailsync.RECONNECT, mailsync.RECONNECT]  # quick, quiet reconnects
    assert len(logs) == 1  # only the third failure in a row is reported


def test_browse_freely_switch_skips_only_the_private_data_ask_for_page_reads(cfg):
    from wisp.sentinel import Action
    s = Stack(cfg)
    tid = create_task(s.db, "Watch", "watch", 60)
    get_chat, get_task = egress(), egress(tid, "https://api.github.com/x")
    assert s.sentinel.evaluate(get_chat).verdict == "ask"  # default: unchanged
    s.sentinel.set_browse_freely(True)
    assert s.sentinel.evaluate(get_chat).verdict == "allow" and s.sentinel.evaluate(get_task).verdict == "allow"
    post = Action("web", "fetch", "egress", target="https://example.com/form", purpose="POST", tainted=True,
                  http_method="POST")
    assert s.sentinel.evaluate(post).verdict == "ask"  # changing things on the web still asks
    cred = Action("web", "fetch", "egress", target="https://api.acme.dev/", purpose="GET", tainted=True,
                  http_method="GET", credentials=["key"])
    s.db.insert("secrets", name="key", value="v", host="", created=0)
    assert s.sentinel.evaluate(cred).verdict == "ask"  # an unbound credential still asks
    s.sentinel.set_browse_freely(False)
    assert s.sentinel.evaluate(get_chat).verdict == "ask"


def test_turning_it_on_releases_waiting_page_reads(cfg):
    from fastapi.testclient import TestClient
    cfg.scheduler_enabled = False
    app = create_app(cfg)
    with TestClient(app, headers={"X-Wisp": "1"}) as c:
        db = app.state.db
        aid = db.insert("approvals", created=0, connector="web", method="fetch", action_class="egress",
                        target="https://x.example/", purpose="GET https://x.example/", status="pending",
                        params={"url": "https://x.example/"}, options=["once", "run", "hour", "always"])
        r = c.put("/api/permissions/browse", json={"on": True}).json()
        assert r["browse_freely"] is True and r["released"] == 1
        assert db.get("approvals", aid)["status"] == "allowed"
        assert c.put("/api/permissions/browse", json={"on": "yes"}).status_code == 400
        assert c.put("/api/permissions/browse", json={"on": False}, headers={"X-Wisp": ""}).status_code == 403
