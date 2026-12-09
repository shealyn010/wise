import time

import pytest
from fastapi.testclient import TestClient

from wisp.app import create_app


@pytest.fixture
def client(cfg):
    app = create_app(cfg)
    with TestClient(app, headers={"X-Wisp": "1"}) as c:
        c.app_state = app.state
        yield c


def wait(pred, timeout=5):
    end = time.time() + timeout
    while time.time() < end:
        v = pred()
        if v:
            return v
        time.sleep(0.02)
    raise AssertionError("timeout")


def onboard(client, **kw):
    body = {"name": "Nova", "avatar": "🦊", "vibe": "Direct and upbeat", "connectors": ["mail", "calendar", "shop"],
            "starter_tasks": ["inbox"]}
    body.update(kw)
    r = client.post("/api/onboarding", json=body)
    assert r.status_code == 200
    return r.json()


def test_index_served(client):
    r = client.get("/")
    assert r.status_code == 200 and "<html" in r.text.lower()
    js = client.get("/static/app.js")
    assert js.status_code == 200 and "javascript" in js.headers["content-type"]
    assert "text/css" in client.get("/static/style.css").headers["content-type"]


def test_onboarding_sets_identity_connectors_tasks_and_ideas(client):
    p = onboard(client)
    assert p["name"] == "Nova" and p["onboarded"] == 1
    conns = {c["id"]: c["connected"] for c in client.get("/api/connections").json()}
    assert conns == {"mail": True, "calendar": True, "shop": True, "web": True, "screen": True, "computer": True,
                     "files": True, "mcp": True, "servers": True}
    tasks = client.get("/api/tasks").json()
    assert [t["title"] for t in tasks] == ["Watch my inbox"]
    assert client.get("/api/ideas").json()
    ident = client.get("/api/memory/identity.md").json()["content"]
    assert "I am Nova" in ident
    assert client.post("/api/onboarding", json={"name": "  "}).status_code == 400


def test_chat_flow_with_approval_over_http(client):
    onboard(client)
    main = client.get("/api/state").json()["threads"][0]["id"]
    r = client.post(f"/api/threads/{main}/messages", json={"text": "email dana@teammail.example saying sounds good"})
    assert r.status_code == 200
    ap = wait(lambda: client.get("/api/approvals", params={"status": "pending"}).json())[0]
    assert client.get("/api/state").json()["pending_approvals"][0]["id"] == ap["id"]
    # scope not offered -> 409, bad decision -> 400
    assert client.post(f"/api/approvals/{ap['id']}", json={"decision": "allow", "scope": "task"}).status_code == 409
    assert client.post(f"/api/approvals/{ap['id']}", json={"decision": "maybe"}).status_code == 400
    assert client.post(f"/api/approvals/{ap['id']}", json={"decision": "allow", "scope": "hour"}).status_code == 200
    wait(lambda: any("sent" in m["content"] for m in client.get(f"/api/threads/{main}/messages").json()
                     if m["role"] == "agent"))
    grants = client.get("/api/permissions").json()["grants"]
    assert grants[0]["scope"] == "hour" and grants[0]["target"] == "dana@teammail.example"
    assert client.delete(f"/api/grants/{grants[0]['id']}").json() == {"ok": True}
    assert client.get("/api/permissions").json()["grants"] == []
    acts = [a["kind"] for a in client.get("/api/activity").json()]
    assert "approval_requested" in acts and "approval_decided" in acts


def test_permissions_matrix_and_validation(client):
    perms = client.get("/api/permissions").json()
    mail = next(c for c in perms["connectors"] if c["connector"] == "mail")
    assert mail["classes"] == {"read": "allow", "write": "ask"}
    r = client.put("/api/permissions", json={"connector": "mail", "action_class": "write", "mode": "deny"})
    mail = next(c for c in r.json()["connectors"] if c["connector"] == "mail")
    assert mail["classes"]["write"] == "deny"
    assert client.put("/api/permissions", json={"connector": "shop", "action_class": "purchase",
                                                 "mode": "allow"}).status_code == 400
    assert client.put("/api/permissions", json={"connector": "mail", "action_class": "purchase",
                                                 "mode": "ask"}).status_code == 400


def test_secrets_never_return_values(client):
    r = client.post("/api/secrets", json={"name": "github", "value": "ghp_SUPERSECRET", "host": "api.github.com"})
    assert "ghp_SUPERSECRET" not in r.text
    row = r.json()[0]
    assert row["surrogate"].startswith("wsp_sur_") and row["host"] == "api.github.com"
    assert "ghp_SUPERSECRET" not in client.get("/api/secrets").text
    assert client.post("/api/secrets", json={"name": "x"}).status_code == 400
    assert client.delete("/api/secrets/github").json() == []


def test_side_threads_and_search(client):
    t = client.post("/api/threads", json={}).json()
    assert t["kind"] == "side"
    client.post(f"/api/threads/{t['id']}/messages", json={"text": "Remember that my sister is called Ana"})
    wait(lambda: len(client.get(f"/api/threads/{t['id']}/messages").json()) >= 2)
    threads = client.get("/api/threads").json()
    assert threads[0]["kind"] == "main"
    renamed = next(x for x in threads if x["id"] == t["id"])
    assert renamed["title"].startswith("Remember that my sister")
    hits = client.get("/api/search", params={"q": "Ana"}).json()
    assert hits and hits[0]["thread_id"] == t["id"]
    main = threads[0]["id"]
    assert client.patch(f"/api/threads/{main}", json={"archived": 1}).status_code == 400


def test_stop_endpoint(client):
    onboard(client)
    main = client.get("/api/state").json()["threads"][0]["id"]
    client.post(f"/api/threads/{main}/messages", json={"text": "email bob@example.com saying hi"})
    wait(lambda: client.get("/api/approvals", params={"status": "pending"}).json())
    assert client.post(f"/api/threads/{main}/stop").json() == {"stopped": True}
    assert client.get("/api/approvals", params={"status": "expired"}).json()
    assert client.post(f"/api/threads/{main}/stop").json() == {"stopped": False}


def test_goals_tree_crud_and_progress(client):
    g = client.post("/api/goals", json={"title": "Learn Spanish", "steps": ["Pick an app", "Practice daily"]}).json()
    tree = client.get("/api/goals").json()
    assert tree[0]["title"] == "Learn Spanish" and len(tree[0]["children"]) == 2
    step = tree[0]["children"][0]
    client.patch(f"/api/goals/{step['id']}", json={"status": "done"})
    assert client.get("/api/goals").json()[0]["progress"] == 0.5
    sub = client.post("/api/goals", json={"title": "Find a tutor", "parent_id": g["id"]}).json()
    assert len(client.get("/api/goals").json()[0]["children"]) == 3
    assert client.patch(f"/api/goals/{g['id']}", json={"parent_id": g["id"]}).status_code == 400
    assert client.patch(f"/api/goals/{g['id']}", json={"status": "weird"}).status_code == 400
    deleted = client.delete(f"/api/goals/{g['id']}").json()["deleted"]
    assert sub["id"] in deleted and client.get("/api/goals").json() == []
    assert client.post("/api/goals", json={"title": ""}).status_code == 400


def test_goal_discuss_opens_side_chat(client):
    g = client.post("/api/goals", json={"title": "Run a 10k", "steps": ["Buy shoes"]}).json()
    t = client.post(f"/api/goals/{g['id']}/discuss").json()
    assert t["kind"] == "side" and "Run a 10k" in t["title"]
    msgs = wait(lambda: [m for m in client.get(f"/api/threads/{t['id']}/messages").json() if m["role"] == "agent"])
    assert "Buy shoes" in msgs[-1]["content"]


def test_ideas_start_and_dismiss(client):
    onboard(client)
    ideas = client.get("/api/ideas").json()
    first, second = ideas[0], ideas[1]
    msg = client.post(f"/api/ideas/{first['id']}/start").json()
    assert msg["content"] == first["prompt"] and msg["role"] == "user"
    client.post(f"/api/ideas/{second['id']}/dismiss", json={"feedback": "not relevant"})
    remaining = {i["id"] for i in client.get("/api/ideas").json()}
    assert first["id"] not in remaining and second["id"] not in remaining
    assert client.get("/api/ideas", params={"status": "dismissed"}).json()[0]["feedback"] == "not relevant"
    assert client.post("/api/ideas/refresh").json()["added"] == 0  # no duplicates by title


def test_tasks_run_now_history_and_edit(client):
    t = client.post("/api/tasks", json={"title": "Stretch", "instruction": "Remind the user: stretch",
                                         "interval_minutes": 45}).json()
    run = client.post(f"/api/tasks/{t['id']}/run").json()
    assert run["summary"] == "⏰ Reminder: stretch" and run["surfaced"] == 1
    tasks = client.get("/api/tasks").json()
    assert tasks[0]["runs"][0]["id"] == run["id"]
    client.patch(f"/api/tasks/{t['id']}", json={"enabled": 0})
    assert client.get("/api/tasks").json()[0]["enabled"] == 0
    client.delete(f"/api/tasks/{t['id']}")
    assert client.get("/api/tasks").json() == []
    assert client.post("/api/tasks", json={"title": "x"}).status_code == 400


def test_artifacts_are_sandboxed(client):
    main = client.get("/api/state").json()["threads"][0]["id"]
    client.post(f"/api/threads/{main}/messages", json={"text": "Make me a spending tracker"})
    art = wait(lambda: client.get("/api/artifacts").json())[0]
    page = client.get(f"/a/{art['id']}")
    assert page.status_code == 200 and "Spending tracker" in page.text
    csp = page.headers["content-security-policy"]
    assert "sandbox" in csp and "default-src 'none'" in csp
    assert client.get("/a/9999").status_code == 404


def test_memory_and_files(client, cfg):
    assert {m["name"] for m in client.get("/api/memory").json()} >= {"user.md", "identity.md"}
    client.put("/api/memory/user.md", json={"content": "# About my user\n- Likes tea\n"})
    assert "Likes tea" in client.get("/api/memory/user.md").json()["content"]
    assert client.get("/api/memory/..%2Fsecret.md").status_code in (400, 404)
    (cfg.workspace / "files" / "notes.txt").write_text("hello", encoding="utf-8")
    assert client.get("/api/files").json()[0]["path"] == "notes.txt"
    assert client.get("/api/files/notes.txt").text == "hello"
    for raw in ("/api/files/..%2Fwisp.db", "/api/files/..%5Cwisp.db", "/api/files/%2e%2e/%2e%2e/wisp.db"):
        assert client.get(raw).status_code == 404, raw


def test_profile_update_validation(client):
    assert client.put("/api/profile", json={"proactivity": "low", "name": "Pip"}).json()["name"] == "Pip"
    assert client.put("/api/profile", json={"proactivity": "loud"}).status_code == 400


def test_dev_incoming_mail(client):
    m = client.post("/api/dev/incoming-mail", json={}).json()
    assert m["unread"] == 1 and m["folder"] == "inbox"


def test_ideas_reconcile_with_state(client):
    titles = lambda: {i["title"] for i in client.get("/api/ideas").json()}
    assert "Set your first goal" in titles()
    client.post("/api/goals", json={"title": "Read more", "steps": ["Pick a book"]})
    t = titles()
    assert "Set your first goal" not in t
    assert "Next step: Pick a book" in t


def test_pending_approvals_expire_on_restart(cfg):
    app = create_app(cfg)
    with TestClient(app, headers={"X-Wisp": "1"}) as c:
        main = c.get("/api/state").json()["threads"][0]["id"]
        c.post("/api/connections/mail", json={"connected": True})
        c.post(f"/api/threads/{main}/messages", json={"text": "email bob@example.com saying hi"})
        wait(lambda: c.get("/api/approvals", params={"status": "pending"}).json())
    with TestClient(create_app(cfg), headers={"X-Wisp": "1"}) as c2:
        assert c2.get("/api/approvals", params={"status": "pending"}).json() == []
        assert c2.get("/api/approvals", params={"status": "expired"}).json()


def test_messages_carry_the_current_approval_state(cfg):
    """An approval decided elsewhere (pet, bot) must not show as pending when a chat is opened later."""
    from wisp.app import create_app
    from fastapi.testclient import TestClient
    cfg.scheduler_enabled = False
    app = create_app(cfg)
    with TestClient(app, headers={"X-Wisp": "1"}) as c:
        db = app.state.db
        tid = db.main_thread_id
        aid = db.insert("approvals", created=0, connector="mail", method="send", action_class="write",
                        purpose="Send an email", status="pending", thread_id=tid)
        db.insert("messages", thread_id=tid, role="agent", kind="approval", content="Send an email",
                  meta={"approval_id": aid}, created=1)
        card = [m for m in c.get(f"/api/threads/{tid}/messages").json() if m["kind"] == "approval"][-1]
        assert card["approval"]["status"] == "pending"
        db.update("approvals", aid, status="allowed")  # decided in another window
        card = [m for m in c.get(f"/api/threads/{tid}/messages").json() if m["kind"] == "approval"][-1]
        assert card["approval"]["status"] == "allowed"


def test_goal_log_says_how_many_entries_there_are_and_loads_older_ones(client):
    db = client.app_state.db
    gid = client.post("/api/goals", json={"title": "Watch chips"}).json()["id"]
    for i in range(45):
        db.insert("goal_log", goal_id=gid, ts=float(i), kind="progress", text=f"entry {i}", untrusted=0)
    g = next(x for x in client.get("/api/goals").json() if x["id"] == gid)
    assert len(g["log"]) == 20 and g["log_total"] == 45 and g["log"][0]["text"] == "entry 44"
    page = client.get(f"/api/goals/{gid}/log", params={"before": g["log"][-1]["id"], "limit": 20}).json()
    assert [e["text"] for e in page["entries"]] == [f"entry {i}" for i in range(24, 4, -1)] and page["older"] == 5
    last = client.get(f"/api/goals/{gid}/log", params={"before": page["entries"][-1]["id"]}).json()
    assert len(last["entries"]) == 5 and last["older"] == 0
    assert client.get("/api/goals/999999/log").status_code == 404
    assert client.get(f"/api/goals/{gid}/runs").json() == {"runs": [], "older": 0}


def test_wisp_goal_command_sends_one_sentence_to_the_main_chat(client):
    from wisp.app import GOAL_PROMPT, send_goal
    onboard(client)
    out = send_goal("持续关注半导体板块，有大事告诉我", client=client, poll=0.05, wait=10)
    main = next(t for t in client.get("/api/state").json()["threads"] if t["kind"] == "main")
    msgs = client.get(f"/api/threads/{main['id']}/messages").json()
    mine = [m for m in msgs if m["role"] == "user"]
    assert mine[-1]["content"] == GOAL_PROMPT.format(text="持续关注半导体板块，有大事告诉我")
    replies = [m for m in msgs if m["role"] == "agent" and m["id"] > mine[-1]["id"] and m["kind"] in ("text", "notice")]
    assert out == replies[-1]["content"]  # this request's own reply, not an older message
