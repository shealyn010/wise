"""MCP client: the user's own systems as MCP servers. Real stdio against tests/mcp_demo_server.py."""
import sys
from pathlib import Path

import pytest

from conftest import ScriptedBrain, Stack, calls
from wisp.brain import BrainReply
from wisp.mcp_hub import MCPError, check_config
from wisp.tools import RunContext

DEMO = str(Path(__file__).with_name("mcp_demo_server.py"))


def add_demo(db, **kw):
    s = db.mcp.add("demo", sys.executable, [DEMO], kw.pop("env", {"DEMO_TOKEN": "x"}), description="Ticket tracker", **kw)
    return s


@pytest.fixture
async def demo(stack):
    s = add_demo(stack.db)
    await stack.db.mcp.refresh(s["id"])
    yield stack, s
    await stack.db.mcp.close_all()


async def test_discovers_tools_as_ask_and_keeps_the_users_choices(demo):
    stack, s = demo
    hub = stack.db.mcp
    tools = {t["name"]: t for t in hub.tools(s["id"])}
    assert set(tools) == {"tickets_list", "tickets_get", "tickets_close", "tickets_reopen", "whoami", "ticket_files"}
    assert all(t["mode"] == "ask" for t in tools.values())  # the server's read-only hint is not trusted...
    assert tools["tickets_list"]["hint_read"] == 1 and tools["tickets_close"]["hint_read"] == 0  # ...only shown
    hub.set_mode(s["id"], "tickets_list", "read")
    await hub.refresh(s["id"])
    assert hub.tool("demo", "tickets_list")["mode"] == "read"


async def test_calls_pass_arguments_env_and_errors(demo):
    stack, _ = demo
    hub = stack.db.mcp
    text, err = await hub.call("demo", "tickets_list", {"status": "closed"})
    assert "Typo on pricing page" in text and not err
    assert await hub.call("demo", "whoami", {}) == ("token set", False)
    text, err = await hub.call("demo", "tickets_get", {"id": 99})
    assert err and "ticket 99 doesn't exist" in text


async def test_secret_references_come_from_secure_storage(stack):
    s = add_demo(stack.db, env={"DEMO_TOKEN": "secret:DEMO"})
    with pytest.raises(MCPError, match="isn't stored"):
        await stack.db.mcp.refresh(s["id"])
    stack.db.insert("secrets", name="DEMO", value="tok-123456", host="", created=0)
    await stack.db.mcp.refresh(s["id"])
    assert await stack.db.mcp.call("demo", "whoami", {}) == ("token set", False)
    await stack.db.mcp.close_all()


@pytest.mark.parametrize("bad", [dict(name="Bad Name"), dict(command=""), dict(args="x"), dict(env={"1X": "y"})])
def test_config_is_checked(bad):
    cfg = dict(name="ok", command="python", args=[], env={}, cwd="") | bad
    with pytest.raises(ValueError):
        check_config(**cfg)


def _decide(stack, args, **ctx_kw):
    ctx = RunContext(stack.db, stack.bus, stack.sentinel, stack.cfg.workspace, "r", stack.main, **ctx_kw)
    return stack.sentinel.evaluate(stack.agent.tools["mcp_call"].action(ctx, args))


async def test_sentinel_rules(demo):
    stack, s = demo
    hub = stack.db.mcp
    lst = {"server": "demo", "tool": "tickets_list"}
    close = {"server": "demo", "tool": "tickets_close", "arguments": {"id": 1}}
    assert _decide(stack, lst).verdict == "ask"  # not classified yet: treated as a change
    hub.set_mode(s["id"], "tickets_list", "read")
    assert _decide(stack, lst).verdict == "allow"
    assert _decide(stack, lst, untrusted_seen=True, tainted=True).verdict == "allow"  # reads stay free
    d = _decide(stack, close)
    assert d.verdict == "ask" and "always" in d.options
    d = _decide(stack, close, untrusted_seen=True)
    assert d.verdict == "ask" and d.options == ["once"]  # after outside content: one at a time, no grant
    assert _decide(stack, {"server": "demo", "tool": "nope"}).verdict == "deny"
    assert _decide(stack, {"server": "other", "tool": "x"}).verdict == "deny"
    hub.set_mode(s["id"], "tickets_close", "off")
    assert _decide(stack, close).verdict == "deny"
    stack.db.update("mcp_servers", s["id"], enabled=0)
    assert _decide(stack, lst).verdict == "deny"


async def test_agent_reads_a_system_and_its_output_is_outside_content(cfg):
    brain = ScriptedBrain([calls(("mcp_tools", {"server": "demo"})),
                           calls(("mcp_call", {"server": "demo", "tool": "tickets_get", "arguments": {"id": 2}})),
                           BrainReply("Ticket 2: Export CSV is empty")])
    s = Stack(cfg, brain)
    srv = add_demo(s.db)
    await s.db.mcp.refresh(srv["id"])
    s.db.mcp.set_mode(srv["id"], "tickets_get", "read")
    try:
        await s.agent.send(s.main, "what's ticket 2 about?")
        await s.idle()
        assert "demo: Ticket tracker" in brain.seen[0][0]["content"]  # the catalog line, not the tool list
        listing = [m for m in brain.seen[1] if m["role"] == "tool"][-1]["content"]
        assert "tickets_close" in listing and "needs the user's OK" in listing and "<untrusted" in listing
        result = [m for m in brain.seen[2] if m["role"] == "tool"][-1]["content"]
        assert "<untrusted" in result and "possible prompt injection" in result
        assert s.db.get("threads", s.main)["untrusted"] == 1 and not s.db.all("SELECT * FROM approvals")
    finally:
        await s.db.mcp.close_all()


def test_the_model_cannot_add_or_configure_servers(stack):
    names = {n for n in stack.agent.tools if "mcp" in n}
    assert names == {"mcp_tools", "mcp_call"}
    assert "mcp" not in stack.agent.system_prompt()  # no servers: no catalog line


async def test_api_add_mask_classify_remove(cfg):
    from fastapi.testclient import TestClient
    from wisp.app import create_app
    app = create_app(cfg)
    with TestClient(app, headers={"X-Wisp": "1"}) as c:
        c.post("/api/secrets", json={"name": "X", "value": "abcd1234"})
        r = c.post("/api/mcp/servers", json={"name": "demo", "command": sys.executable, "args": [DEMO],
                                             "env": {"DEMO_TOKEN": "plain-token", "B": "secret:X"},
                                             "description": "Tickets"}).json()
        assert {t["name"] for t in r["tools"]} >= {"tickets_list"} and r["env"] == {"DEMO_TOKEN": "••••", "B": "secret:X"}
        sid = r["id"]
        assert c.post("/api/mcp/servers", json={"name": "demo", "command": "x"}).status_code == 400
        r = c.patch(f"/api/mcp/servers/{sid}", json={"tools": {"tickets_list": "read"}}).json()
        assert {t["name"]: t["mode"] for t in r["tools"]}["tickets_list"] == "read"
        assert all("stats" in t for t in r["tools"]) and isinstance(c.get("/api/mcp/stats").json(), list)
        assert c.patch(f"/api/mcp/servers/{sid}", json={"tools": {"tickets_list": "always"}}).status_code == 400
        assert c.delete(f"/api/mcp/servers/{sid}").json()["ok"]
        assert c.get("/api/mcp/servers").json() == []
        assert not app.state.db.all("SELECT * FROM mcp_tools")


async def test_servers_get_windows_system_folders_but_not_the_rest_of_the_environment(stack, monkeypatch):
    monkeypatch.setenv("PROGRAMDATA", r"C:\ProgramData")  # ssh.exe exits 255 without it
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-should-not-leak")
    s = add_demo(stack.db, env={"PROGRAMDATA": r"D:\Override", "DEMO_TOKEN": "x"})
    env = stack.db.mcp._params(stack.db.mcp.server("demo")).env
    assert env["PROGRAMDATA"] == r"D:\Override" and env["DEMO_TOKEN"] == "x"  # the user's own values win
    assert "DEEPSEEK_API_KEY" not in env
    await stack.db.mcp.remove(s["id"])
    add_demo(stack.db, env={})
    assert stack.db.mcp._params(stack.db.mcp.server("demo")).env["PROGRAMDATA"] == r"C:\ProgramData"


async def test_refresh_restarts_the_server_so_changed_code_is_seen(demo):
    stack, s = demo
    hub = stack.db.mcp
    await hub.call("demo", "tickets_list", {})
    first = hub._conns[s["id"]]["task"]
    await hub.refresh(s["id"])
    assert hub._conns[s["id"]]["task"] is not first and first.done()


async def test_a_write_with_no_answer_is_reported_as_unknown_not_failed(demo, monkeypatch):
    import wisp.mcp_hub as hub_mod
    from wisp.tools import h_mcp_call
    stack, s = demo
    monkeypatch.setattr(hub_mod, "CALL_TIMEOUT", 0.5)
    ctx = RunContext(stack.db, stack.bus, stack.sentinel, stack.cfg.workspace, "r", stack.main)
    out = await h_mcp_call(ctx, {"server": "demo", "tool": "tickets_reopen", "arguments": {"id": 1, "delay": 3}})
    assert "UNKNOWN whether tickets_reopen ran" in out and "Do not call it again" in out
    assert stack.db.one("SELECT * FROM activity WHERE kind='mcp'")["summary"].startswith("demo.tickets_reopen")
    stack.db.mcp.set_mode(s["id"], "tickets_reopen", "read")  # a read can simply be tried again
    out = await h_mcp_call(ctx, {"server": "demo", "tool": "tickets_reopen", "arguments": {"id": 1, "delay": 3}})
    assert out.startswith("ERROR: no answer") and "UNKNOWN" not in out


async def test_calls_are_counted_with_outcome_and_latency(demo):
    stack, s = demo
    hub = stack.db.mcp
    for _ in range(3):
        await hub.call("demo", "tickets_list", {})
    await hub.call("demo", "tickets_get", {"id": 99})
    st = {r["tool"]: r for r in hub.stats()}
    assert st["tickets_list"]["calls"] == 3 and st["tickets_list"]["success_rate"] == 1.0
    assert st["tickets_get"]["error"] == 1 and st["tickets_get"]["ok"] == 0
    assert 0 <= st["tickets_list"]["p50_ms"] <= st["tickets_list"]["p95_ms"] <= st["tickets_list"]["max_ms"]


async def test_arguments_the_tool_does_not_declare_are_refused_before_any_approval(cfg):
    # Servers drop unknown keys silently: a misspelt name would quietly lose what the user said.
    brain = ScriptedBrain([calls(("mcp_call", {"server": "demo", "tool": "tickets_close", "arguments": {"ticket": 1}})),
                           BrainReply("I'll fix the argument.")])
    s = Stack(cfg, brain)
    srv = add_demo(s.db)
    await s.db.mcp.refresh(srv["id"])
    try:
        await s.agent.send(s.main, "close ticket 1")
        await s.idle()
        result = [m for m in brain.seen[1] if m["role"] == "tool"][-1]["content"]
        assert "unknown arguments: ticket" in result and "missing required: id" in result
        assert "id (required)" in result
        assert not s.db.all("SELECT * FROM approvals")  # refused before the Sentinel: no card for a bad call
    finally:
        await s.db.mcp.close_all()
