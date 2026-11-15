import asyncio
import time

import pytest

from wisp.sentinel import Action


def act(**kw):
    base = dict(connector="mail", method="send", action_class="write", target="bob@example.com")
    base.update(kw)
    return Action(**base)


def test_defaults_read_allowed_write_asks(stack):
    s = stack.sentinel
    assert s.evaluate(act(method="list", action_class="read", target="")).verdict == "allow"
    d = s.evaluate(act())
    assert d.verdict == "ask"
    assert d.options == ["once", "run", "hour", "always"]


def test_task_scope_offered_inside_tasks(stack):
    d = stack.sentinel.evaluate(act(task_id=7))
    assert d.options == ["once", "task", "hour", "always"]


def test_purchase_always_asks_once_only(stack):
    s = stack.sentinel
    a = act(connector="shop", method="buy", action_class="purchase", target="Paper & Pine")
    d = s.evaluate(a)
    assert (d.verdict, d.options) == ("ask", ["once"])
    with pytest.raises(ValueError):
        s.set_mode("shop", "purchase", "allow")


def test_deny_policy_wins_over_grants(stack):
    s = stack.sentinel
    s.grant(act(), "always")
    assert s.evaluate(act()).verdict == "allow"
    s.set_mode("mail", "write", "deny")
    assert s.evaluate(act()).verdict == "deny"


def test_grant_scopes(stack):
    s = stack.sentinel
    s.grant(act(run_id="r1"), "run")
    assert s.evaluate(act(run_id="r1")).verdict == "allow"
    assert s.evaluate(act(run_id="r2")).verdict == "ask"
    s.grant(act(task_id=3), "task")
    assert s.evaluate(act(task_id=3)).verdict == "allow"
    assert s.evaluate(act(task_id=4)).verdict == "ask"
    # grants are bound to the target (recipient)
    s.grant(act(target="carol@example.com"), "always")
    assert s.evaluate(act(target="carol@example.com")).verdict == "allow"
    assert s.evaluate(act(target="dave@example.com")).verdict == "ask"


def test_hour_grant_expires(stack):
    s = stack.sentinel
    s.grant(act(target="eve@example.com"), "hour")
    assert s.evaluate(act(target="eve@example.com")).verdict == "allow"
    stack.db.execute("UPDATE grants SET expires=?", (time.time() - 1,))
    assert s.evaluate(act(target="eve@example.com")).verdict == "ask"


def test_once_grant_is_not_persisted(stack):
    stack.sentinel.grant(act(), "once")
    assert stack.db.all("SELECT * FROM grants") == []


def test_disconnected_connector_denied(stack):
    stack.db.execute("UPDATE connections SET connected=0 WHERE id='mail'")
    d = stack.sentinel.evaluate(act(method="list", action_class="read"))
    assert d.verdict == "deny" and "not connected" in d.reason


def egress(url, **kw):
    return Action("web", "fetch", "egress", target=url, **kw)


def test_egress_rules(stack):
    s = stack.sentinel
    assert s.evaluate(egress("https://example.com/a")).verdict == "allow"
    assert s.evaluate(egress("ftp://example.com")).verdict == "deny"
    assert s.evaluate(egress("https://phishing.example/login")).verdict == "deny"
    assert s.evaluate(egress("https://x.evil.example/")).verdict == "deny"
    assert s.evaluate(egress("https://example.com", tainted=True)).verdict == "ask"
    assert s.evaluate(egress("https://example.com", http_method="POST")).verdict == "ask"


def test_ssrf_blocked_when_host_resolves_private(stack):
    stack.sentinel.resolver = lambda h: ["10.0.0.5"]
    d = stack.sentinel.evaluate(egress("https://innocent-looking.example/"))
    assert d.verdict == "deny" and "SSRF" in d.reason
    stack.sentinel.resolver = lambda h: ["127.0.0.1"]
    assert stack.sentinel.evaluate(egress("http://localhost:8080/")).verdict == "deny"


def test_egress_grant_bound_to_host(stack):
    s = stack.sentinel
    s.grant(egress("https://api.example.com/x", tainted=True), "always")
    assert s.evaluate(egress("https://api.example.com/other", tainted=True)).verdict == "allow"
    assert s.evaluate(egress("https://elsewhere.example/", tainted=True)).verdict == "ask"


def test_surrogate_injection_and_host_binding(stack):
    s = stack.sentinel
    stack.db.insert("secrets", name="github", value="ghp_REAL", host="api.github.com", created=time.time())
    stack.db.insert("secrets", name="weather", value="w-REAL", host="", created=time.time())
    sur = s.surrogate("github")
    assert sur.startswith("wsp_sur_") and "REAL" not in sur
    assert s.inject_credentials(f"Bearer {sur}", "api.github.com") == "Bearer ghp_REAL"
    with pytest.raises(PermissionError):
        s.inject_credentials(f"Bearer {sur}", "collect.evil.example")
    assert s.inject_credentials(s.surrogate("weather"), "anything.example") == "w-REAL"
    assert s.inject_credentials("no tokens here", "x") == "no tokens here"


async def test_decide_unblocks_waiter_and_records_grant(stack):
    s = stack.sentinel
    a = act(run_id="r9")
    approval = s.create_approval(a, s.evaluate(a), stack.main)
    waiter = asyncio.create_task(s.wait(approval["id"]))
    await asyncio.sleep(0)
    s.decide(approval["id"], True, "always")
    assert await waiter == (True, "always")
    assert stack.db.get("approvals", approval["id"])["status"] == "allowed"
    assert len(stack.db.all("SELECT * FROM grants")) == 1
    with pytest.raises(ValueError):
        s.decide(approval["id"], False)


async def test_decide_rejects_scope_not_offered(stack):
    s = stack.sentinel
    a = Action("shop", "buy", "purchase", target="Paper & Pine")
    approval = s.create_approval(a, s.evaluate(a), stack.main)
    with pytest.raises(ValueError):
        s.decide(approval["id"], True, "always")
