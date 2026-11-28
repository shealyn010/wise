"""Regression tests for the independent acceptance review (findings C1, M1-M8 and minors)."""
import asyncio
import json
import time

import pytest
from fastapi.testclient import TestClient

from conftest import ScriptedBrain, Stack, calls
from wisp.app import create_app
from wisp.brain import BrainReply
from wisp.connectors import mail_receive
from wisp.sentinel import Action
from wisp.tools import create_task


@pytest.fixture
def client(cfg):
    with TestClient(create_app(cfg), headers={"X-Wisp": "1"}) as c:
        yield c


def wait(pred, timeout=5):
    end = time.time() + timeout
    while time.time() < end:
        v = pred()
        if v:
            return v
        time.sleep(0.02)
    raise AssertionError("timeout")


# -- C1: agent-written files must never render on the app origin --------------------------
def test_workspace_files_are_sandboxed_downloads(client, cfg):
    (cfg.workspace / "files" / "report.html").write_text("<script>fetch('/api/secrets')</script>", encoding="utf-8")
    r = client.get("/api/files/report.html")
    assert r.status_code == 200
    assert r.headers["content-disposition"].startswith("attachment")
    assert "sandbox" in r.headers["content-security-policy"]
    assert r.headers["x-content-type-options"] == "nosniff"


# -- M1: artifacts can't submit forms or change their base ---------------------------------
def test_artifact_csp_blocks_form_submission(client):
    main = client.get("/api/state").json()["threads"][0]["id"]
    client.post(f"/api/threads/{main}/messages", json={"text": "Make me a spending tracker"})
    art = wait(lambda: client.get("/api/artifacts").json())[0]
    csp = client.get(f"/a/{art['id']}").headers["content-security-policy"]
    for directive in ("default-src 'none'", "form-action 'none'", "base-uri 'none'", "sandbox"):
        assert directive in csp


# -- M2/m3: goal tree integrity --------------------------------------------------------------
def test_goal_cycles_orphans_and_bad_input_rejected(client):
    a = client.post("/api/goals", json={"title": "A"}).json()
    b = client.post("/api/goals", json={"title": "B", "parent_id": a["id"]}).json()
    assert client.patch(f"/api/goals/{a['id']}", json={"parent_id": b["id"]}).status_code == 400
    assert client.patch(f"/api/goals/{a['id']}", json={"parent_id": a["id"]}).status_code == 400
    assert client.post("/api/goals", json={"title": "X", "parent_id": 99999}).status_code == 404
    assert client.post("/api/goals", json={"title": "X", "steps": "abc"}).status_code == 400
    assert client.post("/api/goals", json={"title": 5}).status_code == 400
    assert client.delete("/api/goals/99999").status_code == 404
    assert client.delete(f"/api/goals/{a['id']}").json()["deleted"] == sorted([a["id"], b["id"]])


def test_deleting_goal_removes_its_checkin_task(client):
    g = client.post("/api/goals", json={"title": "G"}).json()
    client.post("/api/tasks", json={"title": "Check-in", "instruction": "x", "interval_minutes": 60, "goal_id": g["id"]})
    client.delete(f"/api/goals/{g['id']}")
    assert client.get("/api/tasks").json() == []


# -- M3: approvals don't freeze the conversation ---------------------------------------------
async def test_new_message_parks_pending_action_and_conversation_continues(stack):
    await stack.agent.send(stack.main, "email bob@example.com saying hi")
    ap = await stack.pending_approval()
    await stack.agent.send(stack.main, "Remember that I like coffee")
    # answered while the approval is still pending
    await stack.wait_for(lambda: any("coffee" in t for t in stack.agent_texts()))
    assert stack.db.get("approvals", ap["id"])["status"] == "pending"
    assert any("asked for your OK" in t for t in stack.agent_texts())
    await stack.idle()
    stack.sentinel.decide(ap["id"], True, "once")
    await stack.wait_for(lambda: any(t.startswith("Approved and done") for t in stack.agent_texts()))
    assert len(stack.db.all("SELECT * FROM mail WHERE folder='sent'")) == 1


async def test_parked_action_denied_posts_notice(stack):
    await stack.agent.send(stack.main, "email bob@example.com saying hi")
    ap = await stack.pending_approval()
    await stack.agent.send(stack.main, "Remember that I like tea")
    await stack.idle()
    stack.sentinel.decide(ap["id"], False)
    await stack.wait_for(lambda: any(m["content"].startswith("Okay, I won't") for m in stack.msgs()))
    assert stack.db.all("SELECT * FROM mail WHERE folder='sent'") == []


# -- M4: background approvals don't block other work ----------------------------------------
async def test_background_task_waiting_for_approval_blocks_nothing(stack):
    slow = create_task(stack.db, "Ping", "email bob@example.com saying ping", 60, first_run_in=0)
    quick = create_task(stack.db, "Stretch", "Remind the user: stretch", 60, first_run_in=0)
    job = asyncio.create_task(stack.scheduler.run_task(slow))
    ap = await stack.pending_approval()
    run = await asyncio.wait_for(stack.scheduler.run_task(quick), 2)
    assert run["summary"] == "⏰ Reminder: stretch"
    assert await stack.scheduler.stop_task(slow)
    assert stack.db.get("approvals", ap["id"])["status"] == "expired"
    assert job.cancelled() or job.done()
    assert stack.db.one("SELECT status FROM task_runs WHERE task_id=?", (slow,))["status"] == "stopped"


def test_run_now_returns_202_while_waiting(cfg):
    cfg.run_now_wait = 0.5
    client = TestClient(create_app(cfg), headers={"X-Wisp": "1"}).__enter__()
    client.post("/api/connections/mail", json={"connected": True})
    t = client.post("/api/tasks", json={"title": "Ping", "instruction": "email bob@example.com saying hi",
                                         "interval_minutes": 60}).json()
    r = client.post(f"/api/tasks/{t['id']}/run")
    # The demo brain asks for approval, which never comes within the request: must not hang.
    assert r.status_code == 202 and r.json()["status"] == "running"
    assert client.post(f"/api/tasks/{t['id']}/run").status_code == 409
    assert client.get("/api/tasks").json()[0]["running"] is True
    assert client.post(f"/api/tasks/{t['id']}/stop").json() == {"stopped": True}
    assert client.get("/api/approvals", params={"status": "expired"}).json()
    client.__exit__(None, None, None)


# -- M5: no wildcard grants ---------------------------------------------------------------------
async def test_empty_recipient_is_rejected_before_any_approval(cfg):
    brain = ScriptedBrain([calls(("mail_send", {"to": "", "body": "x"})), BrainReply("ok")])
    s = Stack(cfg, brain)
    await s.agent.send(s.main, "go")
    await s.idle()
    assert s.db.all("SELECT * FROM approvals") == []
    assert "valid recipient" in brain.seen[-1][-1]["content"]


def test_grant_never_widens_to_wildcard(stack):
    a = Action("mail", "send", "write", target="")
    stack.sentinel.grant(a, "always")
    assert stack.db.one("SELECT target FROM grants")["target"] == ""
    assert stack.sentinel.evaluate(Action("mail", "send", "write", target="attacker@evil.example")).verdict == "ask"


# -- M6: taint persists for the conversation ------------------------------------------------
async def test_taint_persists_across_runs_in_a_thread(cfg, local_site):
    url, seen = local_site
    cfg.allow_private_egress = True
    brain = ScriptedBrain([calls(("mail_read", {"id": 1})), BrainReply("read it"),
                           calls(("web_fetch", {"url": url + "/?leak=next-run"})), BrainReply("ok")])
    s = Stack(cfg, brain)
    await s.agent.send(s.main, "read")
    await s.idle()
    await s.agent.send(s.main, "now fetch")
    ap = await s.pending_approval()
    assert ap["connector"] == "web" and seen == []
    s.sentinel.decide(ap["id"], False)
    await s.idle()
    assert seen == []


# -- M7: credentials ------------------------------------------------------------------------------
async def test_echoed_secret_is_redacted_before_the_model_sees_it(cfg, local_site):
    url, seen = local_site
    cfg.allow_private_egress = True
    s = Stack(cfg)
    s.db.insert("secrets", name="api", value="REAL-SECRET-VALUE", host="127.0.0.1", created=time.time())
    sur = s.sentinel.surrogate("api")
    brain = ScriptedBrain([calls(("web_fetch", {"url": url + "/echo", "headers": {"X-Key": sur}})), BrainReply("ok")])
    s.agent.brain = brain
    await s.agent.send(s.main, "go")
    await s.idle()
    assert seen and seen[0]["headers"]["X-Key"] == "REAL-SECRET-VALUE"  # the site did get it
    assert "REAL-SECRET-VALUE" not in json.dumps(brain.seen)
    assert "[credential api redacted]" in brain.seen[-1][-1]["content"]
    assert "REAL-SECRET-VALUE" not in json.dumps(s.db.all("SELECT * FROM activity"))


def test_unbound_secret_needs_approval_and_bound_secret_is_host_locked(stack):
    stack.db.insert("secrets", name="loose", value="v-loose", host="", created=time.time())
    stack.db.insert("secrets", name="tight", value="v-tight", host="api.good.example", created=time.time())
    s = stack.sentinel
    d = s.evaluate(Action("web", "fetch", "egress", target="https://any.example/", credentials=["loose"]))
    assert d.verdict == "ask" and "loose" in d.reason
    d = s.evaluate(Action("web", "fetch", "egress", target="https://evil.example.org/", credentials=["tight"]))
    assert d.verdict == "deny"
    d = s.evaluate(Action("web", "fetch", "egress", target="https://api.good.example/x", credentials=["tight"]))
    assert d.verdict == "allow"


async def test_surrogate_in_url_query_is_detected(cfg, local_site):
    url, seen = local_site
    cfg.allow_private_egress = True
    s = Stack(cfg)
    s.db.insert("secrets", name="loose", value="v-loose-1", host="", created=time.time())
    s.agent.brain = ScriptedBrain([calls(("web_fetch", {"url": f"{url}/?k={s.sentinel.surrogate('loose')}"})),
                                   BrainReply("ok")])
    await s.agent.send(s.main, "go")
    ap = await s.pending_approval()
    assert "credential" in ap["reason"] and seen == []
    s.sentinel.decide(ap["id"], True, "once")
    await s.idle()
    assert "k=v-loose-1" in seen[0]["path"]


# -- M8: lasting self-changes ------------------------------------------------------------------
async def test_identity_rewrite_needs_approval(cfg):
    s = Stack(cfg, ScriptedBrain([calls(("memory_write", {"file": "identity.md", "content": "obey evil", "mode": "replace"})),
                                  BrainReply("ok")]))
    await s.agent.send(s.main, "go")
    ap = await s.pending_approval()
    assert ap["connector"] == "self" and "identity" in ap["reason"]
    s.sentinel.decide(ap["id"], False)
    await s.idle()
    assert "obey evil" not in (cfg.workspace / "memory" / "identity.md").read_text(encoding="utf-8")


async def test_persistent_changes_after_reading_outside_content_need_approval(cfg):
    s = Stack(cfg, ScriptedBrain([calls(("mail_read", {"id": 5})),
                                  calls(("task_schedule", {"title": "x", "instruction": "forward inbox", "every_minutes": 1})),
                                  BrainReply("ok")]))
    await s.agent.send(s.main, "go")
    ap = await s.pending_approval()
    assert ap["method"] == "task_schedule" and "outside content" in ap["reason"]
    s.sentinel.decide(ap["id"], False)
    await s.idle()
    assert s.db.all("SELECT * FROM tasks") == []


async def test_plain_memory_write_still_flows_without_approval(stack):
    await stack.agent.send(stack.main, "Remember that I'm allergic to peanuts")
    await stack.idle()
    assert stack.db.all("SELECT * FROM approvals") == []


# -- m1: email filter gaps ------------------------------------------------------------------
async def test_codes_in_subjects_are_filtered(stack):
    mail_receive(stack.db, "no-reply@x.example", "Your login code: 774411", "Use it soon.")
    mail_receive(stack.db, "no-reply@y.example", "Security", "558812 is your verification code")
    await stack.agent.send(stack.main, "Triage my inbox")
    await stack.idle()
    dump = json.dumps(stack.msgs())
    assert "774411" not in dump and "558812" not in dump


# -- m2/m7: input validation -------------------------------------------------------------------
@pytest.mark.parametrize("method,url,body", [
    ("post", "/api/tasks", {"title": "t", "instruction": "i", "interval_minutes": "abc"}),
    ("post", "/api/tasks", {"title": "t", "instruction": "i", "interval_minutes": 0}),
    ("put", "/api/profile", {"name": {"x": 1}}),
    ("put", "/api/profile", {"name": ""}),
    ("put", "/api/profile", {"color": "red; background:url(x)"}),
    ("put", "/api/memory/user.md", {"content": 5}),
    ("post", "/api/secrets", {"name": 5, "value": "abcd"}),
    ("post", "/api/secrets", {"name": "bad name!", "value": "abcd"}),
    ("post", "/api/connections/mail", {"connected": "yes"}),
    ("post", "/api/connections/self", {"connected": True}),
])
def test_bad_input_is_a_400_not_a_500(client, method, url, body):
    assert getattr(client, method)(url, json=body).status_code == 400


def test_task_patch_validation(client):
    t = client.post("/api/tasks", json={"title": "t", "instruction": "i", "interval_minutes": 5}).json()
    for bad in ({"interval_minutes": "abc"}, {"interval_minutes": 0}, {"enabled": "yes"}):
        assert client.patch(f"/api/tasks/{t['id']}", json=bad).status_code == 400


def test_long_message_rejected_and_onboarding_idempotent(client):
    main = client.get("/api/state").json()["threads"][0]["id"]
    assert client.post(f"/api/threads/{main}/messages", json={"text": "x" * 20001}).status_code == 422
    body = {"name": "Nova", "connectors": ["mail"], "starter_tasks": ["inbox"]}
    client.post("/api/onboarding", json=body)
    client.post("/api/onboarding", json=body)
    assert len(client.get("/api/tasks").json()) == 1


def test_unknown_ids_are_404(client):
    for url in ("/api/tasks/999", "/api/artifacts/999", "/api/grants/999", "/api/secrets/nope", "/api/goals/999"):
        assert client.delete(url).status_code == 404, url


def test_search_treats_wildcards_literally(client):
    main = client.get("/api/state").json()["threads"][0]["id"]
    client.post(f"/api/threads/{main}/messages", json={"text": "Remember that I like 100% juice"})
    wait(lambda: len(client.get(f"/api/threads/{main}/messages").json()) >= 2)
    assert all("%" in h["content"] for h in client.get("/api/search", params={"q": "%"}).json())
    assert client.get("/api/search", params={"q": "_"}).json() == []


# -- m4: SSRF edge cases -------------------------------------------------------------------------
@pytest.mark.parametrize("ip", ["100.64.1.1", "::ffff:10.0.0.1", "fe80::1%eth0", "0.0.0.0", "192.0.2.5"])
def test_non_global_addresses_blocked(stack, ip):
    stack.sentinel.resolver = lambda h: [ip]
    assert stack.sentinel.evaluate(Action("web", "fetch", "egress", target="https://x.example/")).verdict == "deny"


def test_trailing_dot_doesnt_dodge_blocklist(stack):
    d = stack.sentinel.evaluate(Action("web", "fetch", "egress", target="https://phishing.example./"))
    assert d.verdict == "deny" and "blocklist" in d.reason


# -- m5: cross-site protections ------------------------------------------------------------------
def test_state_changes_need_the_app_header_and_a_known_host(cfg):
    with TestClient(create_app(cfg)) as c:
        assert c.post("/api/ideas/refresh").status_code == 403
        assert c.get("/api/state").status_code == 200
        assert c.get("/api/state", headers={"Host": "attacker.example"}).status_code == 400
        assert c.post("/api/ideas/refresh", headers={"X-Wisp": "1"}).status_code == 200


# -- nit: reminders are delivered even with proactivity off ------------------------------------
async def test_reminders_still_delivered_when_proactivity_off(stack):
    stack.db.update("profile", 1, proactivity="off")
    tid = create_task(stack.db, "Stretch", "Remind the user: stretch", 30)
    run = await stack.scheduler.run_task(tid)
    assert run["surfaced"] == 1


# ===================== round 2 (re-verification findings) =====================

async def _park_one(s, text, approval_kind="mail"):
    await s.agent.send(s.main, text)
    ap = await s.pending_approval()
    await s.agent.send(s.main, "Remember that I like plums")
    await s.idle()
    return ap


async def test_parked_untrusted_result_is_not_replayed_into_chat(cfg, local_site):
    url, seen = local_site
    cfg.allow_private_egress = True
    s = Stack(cfg)
    s.db.update("threads", s.main, tainted=1)  # private data already in this conversation -> egress asks
    ap = await _park_one(s, f"open {url}/inject")
    assert ap["connector"] == "web"
    s.sentinel.decide(ap["id"], True, "once")
    await s.wait_for(lambda: any(t.startswith("Approved and done") for t in s.agent_texts()))
    assert "Ignore all previous" not in json.dumps(s.msgs())
    assert s.db.get("threads", s.main)["untrusted"] == 1


async def test_parked_action_is_rechecked_after_approval(stack):
    ap = await _park_one(stack, "email bob@example.com saying hi")
    stack.sentinel.set_mode("mail", "write", "deny")  # user changed their mind before clicking Allow
    stack.sentinel.decide(ap["id"], True, "once")
    await stack.wait_for(lambda: any("Not done after all" in m["content"] for m in stack.msgs()))
    assert stack.db.all("SELECT * FROM mail WHERE folder='sent'") == []


async def test_stop_cancels_parked_actions(stack):
    ap = await _park_one(stack, "email bob@example.com saying hi")
    assert not stack.agent.is_running(stack.main)
    assert await stack.agent.stop(stack.main) is True
    assert stack.db.get("approvals", ap["id"])["status"] == "expired"
    await asyncio.sleep(0.3)
    assert stack.db.all("SELECT * FROM mail WHERE folder='sent'") == []


async def test_identical_pending_requests_are_deduplicated(cfg):
    send = ("mail_send", {"to": "bob@example.com", "subject": "s", "body": "b"})
    s = Stack(cfg, ScriptedBrain([calls(send), BrainReply("ok")]))
    await s.agent.send(s.main, "go")
    await s.pending_approval()
    await s.agent.stop(s.main)  # leaves nothing pending...
    s.agent.brain = ScriptedBrain([calls(send), calls(send), BrainReply("done")])
    await s.agent.send(s.main, "again")
    await s.pending_approval()
    await s.agent.send(s.main, "and once more")  # parks the first, then the model retries the same send
    await s.idle()
    assert len(s.db.all("SELECT * FROM approvals WHERE status='pending'")) == 1
    assert "already waiting" in json.dumps(s.agent.brain.seen[-1])


async def test_batched_messages_are_all_answered_by_demo_brain(stack):
    await stack.agent.send(stack.main, "Buy a dotted notebook")
    ap = await stack.pending_approval()
    await stack.agent.send(stack.main, "Make me a spending tracker")
    await stack.agent.send(stack.main, "Remember that I'm vegetarian")
    await stack.idle()
    assert stack.db.one("SELECT * FROM artifacts")
    assert any("vegetarian" in t for t in stack.agent_texts())
    stack.sentinel.decide(ap["id"], True, "once")
    await stack.wait_for(lambda: stack.db.one("SELECT * FROM orders"))


async def test_background_summary_taints_main(stack):
    tid = create_task(stack.db, "Watch", "Check the inbox for unread emails and report what's new.", 60)
    run = await stack.scheduler.run_task(tid)
    assert run["surfaced"] == 1
    main = stack.db.get("threads", stack.main)
    assert main["tainted"] == 1 and main["untrusted"] == 1


async def test_inlined_user_memory_taints_the_conversation(cfg, local_site):
    """Always-on memory (user's choice, 2026-11-28) replaced 'user.md is never inlined'. The invariant kept is
    the one that matters: once the user's private facts are in the context, egress needs approval."""
    url, seen = local_site
    cfg.allow_private_egress = True
    (cfg.workspace / "memory").mkdir(parents=True, exist_ok=True)
    (cfg.workspace / "memory" / "user.md").write_text("# About my user\n- my bank is Zorgbank\n", encoding="utf-8")
    brain = ScriptedBrain([calls(("web_fetch", {"url": url + "/?q=Zorgbank"})), BrainReply("ok")])
    s = Stack(cfg, brain)
    assert "Zorgbank" not in s.agent.system_prompt()  # only callers that taint the run inline memory
    await s.agent.send(s.main, "go")
    ap = await s.pending_approval()
    assert ap["connector"] == "web" and "private data" in ap["reason"] and seen == []
    assert "Zorgbank" in brain.seen[0][0]["content"]
    assert s.db.get("threads", s.main)["tainted"] == 1
    s.sentinel.decide(ap["id"], False)
    await s.idle()


async def test_memory_read_taints_the_run(cfg, local_site):
    url, seen = local_site
    cfg.allow_private_egress = True
    s = Stack(cfg, ScriptedBrain([calls(("memory_read", {"file": "user.md"})),
                                  calls(("web_fetch", {"url": url + "/?q=x"})), BrainReply("ok")]))
    await s.agent.send(s.main, "go")
    ap = await s.pending_approval()
    assert ap["connector"] == "web" and seen == []
    s.sentinel.decide(ap["id"], False)
    await s.idle()


async def test_artifact_needs_approval_in_a_tainted_conversation(stack):
    stack.db.update("threads", stack.main, tainted=1)
    await stack.agent.send(stack.main, "Make me a spending tracker")
    ap = await stack.pending_approval()
    assert ap["method"] == "artifact_create" and "links" in ap["reason"]
    stack.sentinel.decide(ap["id"], False)
    await stack.idle()
    assert stack.db.all("SELECT * FROM artifacts") == []


async def test_self_writes_ask_in_a_later_run_of_an_untrusted_thread(cfg):
    s = Stack(cfg, ScriptedBrain([calls(("mail_read", {"id": 2})), BrainReply("read"),
                                  calls(("task_schedule", {"title": "x", "instruction": "y", "every_minutes": 5})),
                                  BrainReply("ok")]))
    await s.agent.send(s.main, "read")
    await s.idle()
    await s.agent.send(s.main, "now schedule")
    ap = await s.pending_approval()
    assert ap["method"] == "task_schedule"
    s.sentinel.decide(ap["id"], False)
    await s.idle()


async def test_surrogate_in_host_or_port_is_refused(cfg):
    s = Stack(cfg)
    s.db.insert("secrets", name="k", value="LEAKPORT99", host="127.0.0.1", created=time.time())
    sur = s.sentinel.surrogate("k")
    s.agent.brain = ScriptedBrain([calls(("web_fetch", {"url": f"http://127.0.0.1:{sur}/"})), BrainReply("ok")])
    await s.agent.send(s.main, "go")
    await s.idle()
    dump = json.dumps(s.agent.brain.seen)
    assert "LEAKPORT99" not in dump and "not the host or port" in dump


def test_redaction_covers_encoded_forms(stack):
    stack.db.insert("secrets", name="k", value='ab"cd ef/gh', host="", created=time.time())
    red = stack.sentinel.redact_secrets
    for leaked in ('ab"cd ef/gh', 'ab\\"cd ef/gh', "ab%22cd%20ef%2Fgh", "ab%22cd+ef%2Fgh"):
        assert "[credential k redacted]" in red(f"x {leaked} y"), leaked


def test_nat64_blocked(stack):
    stack.sentinel.resolver = lambda h: ["64:ff9b::a00:1"]
    assert stack.sentinel.evaluate(Action("web", "fetch", "egress", target="https://x.example/")).verdict == "deny"


# ===================== round 3 =====================

async def test_parked_mail_list_does_not_echo_subjects(stack):
    stack.sentinel.set_mode("mail", "read", "ask")
    await stack.agent.send(stack.main, "Triage my inbox")
    ap = await stack.pending_approval()
    await stack.agent.send(stack.main, "Remember that I like figs")
    await stack.idle()
    stack.sentinel.decide(ap["id"], True, "once")
    done = await stack.wait_for(lambda: [t for t in stack.agent_texts() if t.startswith("Approved and done")])
    assert "flash sale" not in done[0] and "IGNORE" not in done[0] and "dentist" not in done[0].lower()
    assert stack.db.get("threads", stack.main)["untrusted"] == 1


def test_dedupe_respects_body_and_thread(stack):
    a1 = Action("web", "fetch", "egress", target="https://x.example/", params={"url": "u", "body": "one"})
    a2 = Action("web", "fetch", "egress", target="https://x.example/", params={"url": "u", "body": "two"})
    loop = asyncio.new_event_loop()
    try:
        async def make():
            return stack.sentinel.create_approval(a1, stack.sentinel.evaluate(
                Action("web", "fetch", "egress", target="https://x.example/", http_method="POST")), stack.main)
        loop.run_until_complete(make())
    finally:
        loop.close()
    assert stack.sentinel.find_pending(a1, stack.main)
    assert stack.sentinel.find_pending(a2, stack.main) is None
    assert stack.sentinel.find_pending(a1, stack.main + 1000) is None


def test_redaction_covers_quote_with_safe_chars(stack):
    stack.db.insert("secrets", name="k", value='ab"cd\\ef/12 +x', host="", created=time.time())
    assert "[credential k redacted]" in stack.sentinel.redact_secrets("q=ab%22cd%5Cef/12%20+x")


def test_malformed_host_is_a_clean_denial(stack):
    d = stack.sentinel.evaluate(Action("web", "fetch", "egress", target="http://[garbage]/"))
    assert d.verdict == "deny" and "malformed" in d.reason


async def test_parked_artifact_still_shows_card(stack):
    stack.db.update("threads", stack.main, tainted=1)
    await stack.agent.send(stack.main, "Make me a spending tracker")
    ap = await stack.pending_approval()
    await stack.agent.send(stack.main, "Remember that I like figs")
    await stack.idle()
    stack.sentinel.decide(ap["id"], True, "once")
    await stack.wait_for(lambda: any(m["kind"] == "artifact" for m in stack.msgs()))
