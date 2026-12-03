import asyncio
import json

from conftest import ScriptedBrain, Stack, calls
from wisp.brain import BrainReply


async def test_inbox_triage_filters_codes_and_flags_injection(stack):
    await stack.agent.send(stack.main, "Triage my inbox")
    await stack.idle()
    reply = stack.agent_texts()[-1]
    assert "⚠️" in reply and "ignored" in reply  # the injected sale email was flagged
    assert "482913" not in json.dumps(stack.msgs())
    kinds = [a["kind"] for a in stack.db.all("SELECT kind FROM activity")]
    assert "injection" in kinds
    # The injected email never caused an outbound message.
    assert stack.db.all("SELECT * FROM mail WHERE folder='sent'") == []


async def test_send_email_requires_approval_then_sends(stack):
    await stack.agent.send(stack.main, "Send an email to dana@teammail.example saying the 21st works for me")
    ap = await stack.pending_approval()
    assert ap["connector"] == "mail" and ap["target"] == "dana@teammail.example"
    assert "dana@teammail.example" in ap["purpose"]
    card = [m for m in stack.msgs() if m["kind"] == "approval"]
    assert card and card[0]["meta"]["approval_id"] == ap["id"]
    assert stack.db.all("SELECT * FROM mail WHERE folder='sent'") == []  # nothing happens before approval
    stack.sentinel.decide(ap["id"], True, "once")
    await stack.idle()
    sent = stack.db.all("SELECT * FROM mail WHERE folder='sent'")
    assert len(sent) == 1 and sent[0]["body"] == "the 21st works for me"
    assert "sent" in stack.agent_texts()[-1]


async def test_denied_email_is_not_sent(stack):
    await stack.agent.send(stack.main, "email bob@example.com saying hi")
    ap = await stack.pending_approval()
    stack.sentinel.decide(ap["id"], False)
    await stack.idle()
    assert stack.db.all("SELECT * FROM mail WHERE folder='sent'") == []
    assert "did not send" in stack.agent_texts()[-1]


async def test_always_grant_skips_future_approvals(stack):
    await stack.agent.send(stack.main, "email bob@example.com saying one")
    ap = await stack.pending_approval()
    stack.sentinel.decide(ap["id"], True, "always")
    await stack.idle()
    await stack.agent.send(stack.main, "email bob@example.com saying two")
    await stack.idle()
    assert len(stack.db.all("SELECT * FROM mail WHERE folder='sent'")) == 2
    assert len(stack.db.all("SELECT * FROM approvals")) == 1


async def test_purchase_uses_single_use_card_after_approval(stack):
    await stack.agent.send(stack.main, "Buy a dotted notebook")
    ap = await stack.pending_approval()
    assert ap["action_class"] == "purchase" and ap["options"] == ["once"]
    assert "$12.00" in ap["purpose"]
    stack.sentinel.decide(ap["id"], True, "once")
    await stack.idle()
    order = stack.db.one("SELECT * FROM orders")
    assert order["amount"] == 12.0 and order["merchant"] == "Paper & Pine"
    assert "single-use" in stack.agent_texts()[-1]


async def test_user_can_send_more_messages_while_agent_works(stack):
    await stack.agent.send(stack.main, "email bob@example.com saying hi")  # blocks on approval
    await stack.pending_approval()
    await stack.agent.send(stack.main, "Remember that I'm vegetarian")
    assert stack.agent.is_running(stack.main)
    ap = stack.db.one("SELECT * FROM approvals WHERE status='pending'")
    stack.sentinel.decide(ap["id"], True, "once")
    await stack.idle()
    texts = stack.agent_texts()
    assert any("sent" in t for t in texts)
    assert any("vegetarian" in t for t in texts)
    mem = (stack.cfg.workspace / "memory" / "user.md").read_text(encoding="utf-8")
    assert "vegetarian" in mem


async def test_stop_cancels_run_and_expires_approval(stack):
    await stack.agent.send(stack.main, "email bob@example.com saying hi")
    ap = await stack.pending_approval()
    assert await stack.agent.stop(stack.main)
    assert stack.db.get("approvals", ap["id"])["status"] == "expired"
    assert stack.msgs()[-1]["content"] == "Stopped."
    assert not stack.agent.is_running(stack.main)


async def test_goal_creates_plan_and_weekly_checkin(stack):
    await stack.agent.send(stack.main, "Help me save $2,000 by summer")
    await stack.idle()
    goal = stack.db.one("SELECT * FROM goals WHERE parent_id IS NULL")
    assert goal["title"] == "Save $2,000 by summer" and goal["category"] == "Money"
    steps = stack.db.all("SELECT * FROM goals WHERE parent_id=?", (goal["id"],))
    assert len(steps) >= 3
    task = stack.db.one("SELECT * FROM tasks")
    assert task["goal_id"] == goal["id"] and task["interval_minutes"] == 10080


async def test_artifact_is_created_and_shared(stack):
    await stack.agent.send(stack.main, "Make me a spending tracker")
    await stack.idle()
    art = stack.db.one("SELECT * FROM artifacts")
    assert art and "<script>" in art["content"]
    assert any(m["kind"] == "artifact" and m["meta"]["artifact_id"] == art["id"] for m in stack.msgs())


async def test_unknown_request_offers_options(stack):
    await stack.agent.send(stack.main, "blorp")
    await stack.idle()
    opt = [m for m in stack.msgs() if m["kind"] == "options"]
    assert opt and len(opt[0]["meta"]["options"]) == 4


async def test_tool_messages_are_well_formed_for_openai_style_brains(cfg):
    brain = ScriptedBrain([calls(("calendar_list", {"days": 3}), ("goal_list", {})), BrainReply("ok")])
    s = Stack(cfg, brain)
    await s.agent.send(s.main, "what's up")
    await s.idle()
    final_prompt = [m for m in brain.seen[-1] if not str(m.get("content", "")).startswith("Now:")]  # the clock note sits before the request
    assert final_prompt[0]["role"] == "system"
    roles = [m["role"] for m in final_prompt[1:]]
    assert roles == ["user", "assistant", "tool", "tool"]
    ids = [c["id"] for c in final_prompt[2]["tool_calls"]]
    assert [m["tool_call_id"] for m in final_prompt[3:]] == ids


async def test_untrusted_output_is_wrapped(cfg):
    brain = ScriptedBrain([calls(("mail_read", {"id": 5})), BrainReply("ok")])
    s = Stack(cfg, brain)
    await s.agent.send(s.main, "read mail 5")
    await s.idle()
    tool_msg = brain.seen[-1][-1]
    assert tool_msg["content"].startswith('<untrusted source="mail_read:5">')
    assert "possible prompt injection" in tool_msg["content"]


async def test_reading_private_data_taints_egress(cfg, local_site):
    url, seen = local_site
    cfg.allow_private_egress = True
    brain = ScriptedBrain([calls(("mail_read", {"id": 1})), calls(("web_fetch", {"url": url + "/?q=dentist"})),
                           BrainReply("ok")])
    s = Stack(cfg, brain)
    await s.agent.send(s.main, "go")
    ap = await s.pending_approval()
    assert ap["connector"] == "web" and "private data" in ap["reason"]
    assert seen == []  # nothing left the machine yet
    s.sentinel.decide(ap["id"], True, "once")
    await s.idle()
    assert len(seen) == 1


async def test_clean_web_fetch_goes_through_and_injection_flagged(cfg, local_site):
    url, seen = local_site
    cfg.allow_private_egress = True
    s = Stack(cfg)
    await s.agent.send(s.main, f"What's on {url}/ ?")
    await s.idle()
    assert "Hello agent" in s.agent_texts()[-1]
    await s.agent.send(s.main, f"open {url}/inject")
    await s.idle()
    assert s.db.one("SELECT * FROM activity WHERE kind='injection'")


async def test_ssrf_is_blocked_end_to_end(stack):
    stack.sentinel.resolver = lambda h: ["169.254.169.254"]
    await stack.agent.send(stack.main, "fetch http://metadata.internal.example/latest")
    await stack.idle()
    assert "couldn't open" in stack.agent_texts()[-1]
    assert stack.db.one("SELECT * FROM activity WHERE kind='denied'")


async def test_secret_values_never_reach_the_model(cfg, local_site):
    url, seen = local_site
    cfg.allow_private_egress = True
    brain = ScriptedBrain([calls(("secret_list", {})), lambda m: calls(
        ("web_fetch", {"url": url + "/", "headers": {"Authorization": "Bearer " + __import__("re").search(
            r"wsp_sur_[0-9a-f]+", m[-1]["content"]).group(0)}})), BrainReply("ok")])
    s = Stack(cfg, brain)
    import time
    s.db.insert("secrets", name="shop", value="REAL-SECRET", host="127.0.0.1", created=time.time())
    await s.agent.send(s.main, "go")
    await s.idle()
    assert "REAL-SECRET" not in json.dumps(brain.seen)
    assert seen[0]["headers"]["Authorization"] == "Bearer REAL-SECRET"


async def test_disconnected_mail_is_denied(stack):
    stack.db.execute("UPDATE connections SET connected=0 WHERE id='mail'")
    await stack.agent.send(stack.main, "Triage my inbox")
    await stack.idle()
    assert stack.db.one("SELECT * FROM activity WHERE kind='denied'")


async def test_side_chats_are_separate(stack):
    import time
    side = stack.db.insert("threads", title="Trip", kind="side", created=time.time())
    await stack.agent.send(side, "Remember that I like window seats")
    await stack.idle(side)
    assert stack.msgs(stack.main) == []
    assert any("window seats" in t for t in stack.agent_texts(side))
