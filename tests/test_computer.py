"""Computer control: every step is the user's call, passwords are never typed, and the emergency stop wins.

Nothing here touches the real desktop: conftest makes wisp.computer._run refuse, and each test replaces the desktop
functions (elements, click, type_text, press, scroll, open_app) with recorders.
"""
import json

import pytest
from fastapi.testclient import TestClient

from conftest import ScriptedBrain, Stack, calls
from test_i18n import _tr
from wisp import computer, tools, vision
from wisp.brain import BrainReply, DemoBrain
from wisp.sentinel import Action
from wisp.tools import RunContext

REAL_RUN = computer._run  # captured at import, before the autouse fixture swaps it out
PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 16
WINDOW = {"window": "无标题 - 记事本", "items": [
    {"id": 1, "type": "Button", "name": "保存", "x": 640, "y": 512, "password": False, "enabled": True},
    {"id": 2, "type": "Edit", "name": "密码", "x": 300, "y": 200, "password": True, "enabled": True},
    {"id": 3, "type": "Document", "name": "文本编辑器", "x": 500, "y": 400, "password": False, "enabled": True}]}


@pytest.fixture
def desk(monkeypatch):
    """Recorded stand-ins for every function that would touch the desktop."""
    log = []
    monkeypatch.setattr(computer, "elements", lambda: (log.append(("elements",)), json.loads(json.dumps(WINDOW)))[1])
    monkeypatch.setattr(computer, "click", lambda x, y, button="left", double=False: log.append(("click", x, y, button, double)))
    monkeypatch.setattr(computer, "type_text", lambda text: log.append(("type_text", text)))
    monkeypatch.setattr(computer, "press", lambda keys: log.append(("press", keys)))
    monkeypatch.setattr(computer, "scroll", lambda n: log.append(("scroll", n)))
    monkeypatch.setattr(computer, "open_app", lambda name: log.append(("open_app", name)))
    monkeypatch.setattr(vision, "capture_screen", lambda: PNG)
    return log


def act(method="click", target="click “保存” (Button) in “无标题 - 记事本”", **kw):
    params = kw.pop("params", {"action": method})
    return Action("computer", method, "write", target=target, purpose=target, params=params, **kw)


def ctx_for(s, **kw):
    return RunContext(s.db, s.bus, s.sentinel, s.cfg.workspace, "run-1", s.main, **kw)


# -- parsing the UI Automation output ---------------------------------------------------------------
def test_element_json_is_parsed_filtered_and_numbered():
    raw = "\ufeff" + json.dumps({"window": "  无标题 -\n 记事本 ", "items": [
        {"type": "ControlType.Button", "name": "保存", "x": 640, "y": 512, "password": False, "enabled": True},
        {"type": "ControlType.Pane", "name": "background", "x": 1, "y": 1},  # not interactive
        {"type": "ControlType.Edit", "name": "x" * 200, "x": "300", "y": 200.0, "password": True, "enabled": False},
        {"type": "ControlType.Hyperlink", "name": "no position"},
        "garbage",
        {"type": "ControlType.TreeItem", "name": "  a \n b ", "x": 5, "y": 6}]}, ensure_ascii=False)
    out = computer.parse_elements(raw)
    assert out["window"] == "无标题 - 记事本"
    assert [(i["id"], i["type"]) for i in out["items"]] == [(1, "Button"), (2, "Edit"), (3, "TreeItem")]
    assert out["items"][1] == {"id": 2, "type": "Edit", "name": "x" * 80, "x": 300, "y": 200, "password": True,
                               "enabled": False}
    assert out["items"][2]["name"] == "a b" and out["items"][0]["enabled"] is True


def test_element_parsing_edge_cases():
    one = computer.parse_elements(json.dumps({"window": "w", "items": {"type": "ControlType.CheckBox", "name": "c",
                                                                     "x": 1, "y": 2}}))
    assert [i["type"] for i in one["items"]] == ["CheckBox"]  # PowerShell's one-element array
    many = computer.parse_elements(json.dumps({"window": "w", "items": [
        {"type": "ControlType.ListItem", "name": str(n), "x": n, "y": n} for n in range(150)]}))
    assert len(many["items"]) == 60 and many["items"][-1]["id"] == 60
    assert computer.parse_elements("") == {"window": "", "items": []}
    for bad in ("not json", "[1, 2]"):
        with pytest.raises(RuntimeError):
            computer.parse_elements(bad)


# -- the PowerShell builders can't be injected into --------------------------------------------------
def test_builders_reject_injection_before_running_anything(monkeypatch):
    ran = []
    monkeypatch.setattr(computer, "_run", lambda *a, **k: ran.append(a))
    for name in ("notepad & calc", "notepad; calc", "C:\\Windows\\calc.exe", "..\\evil", "notepad -x", "$(calc)",
                 "`calc`", "-Verb", "", "a" * 61, "note'pad", 'note"pad', "notepad | calc", "../x"):
        with pytest.raises(ValueError):
            computer.open_app(name)
    for keys in ("ctrl+s; calc", "ctrl+", "", "ctrl+alt+shift+win+x", "$(calc)", "enterr"):
        with pytest.raises(ValueError):
            computer.press(keys)
    for x, y in (("1; calc", 2), (None, 2), (10 ** 9, 1)):
        with pytest.raises((ValueError, TypeError)):
            computer.click(x, y)
    with pytest.raises(ValueError):
        computer.click(1, 2, button="left; calc")
    for n in ("1)", 0, 21, "x"):
        with pytest.raises(ValueError):
            computer.scroll(n)
    for text in ("", "x" * 2001, None):
        with pytest.raises(ValueError):
            computer.type_text(text)
    assert ran == []


def test_free_text_travels_in_the_environment_not_the_script():
    evil = "'; Start-Process calc; '\"$(calc)\"`"
    script, env = computer.type_job(evil)
    assert "calc" not in script and env == {"WISP_CU_TEXT": evil}
    script, env = computer.open_job("notepad")
    assert "notepad" not in script and env == {"WISP_CU_APP": "notepad"}
    s = computer.keys_script("Ctrl+Shift+N")
    assert "@(17,16,78)" in s
    assert "[WispInput]::Click(10, 20, 8, 16, 2)" in computer.click_script("10", 20, "right", True)
    assert "[WispInput]::Scroll(-3)" in computer.scroll_script(-3)
    assert computer.key_codes("alt+tab") == [0x12, 0x09] and computer.key_codes("enter") == [0x0D]


def test_not_on_windows_says_so(monkeypatch):
    monkeypatch.setattr(computer.os, "name", "posix")
    with pytest.raises(RuntimeError, match="only available on Windows"):
        REAL_RUN("Write-Output hi")


# -- Sentinel -------------------------------------------------------------------------------------------
async def test_computer_actions_ask_and_never_offer_always(cfg):
    s = Stack(cfg)
    d = s.sentinel.evaluate(act(run_id="r1"))
    assert d.verdict == "ask" and d.options == ["once", "run", "hour"]
    assert s.sentinel.evaluate(act(task_id=7)).options == ["once", "task", "hour"]
    ap = s.sentinel.create_approval(act(run_id="r1"), d, None)
    with pytest.raises(ValueError):
        s.sentinel.decide(ap["id"], True, "always")
    s.sentinel.decide(ap["id"], True, "hour")
    assert s.sentinel.evaluate(act()).verdict == "allow"  # the user chose "for 1 hour", for this very step
    assert s.sentinel.evaluate(act(target="press ctrl+s", method="key")).verdict == "ask"  # not a different one
    with pytest.raises(ValueError):
        s.sentinel.set_mode("computer", "write", "allow")
    s.sentinel.set_mode("computer", "write", "deny")
    assert s.sentinel.evaluate(act()).verdict == "deny"


async def test_typing_into_a_password_field_is_denied_even_with_a_grant(cfg):
    s = Stack(cfg)
    pw = act("type", "type “hunter2” into “密码” (Edit) in “登录”", params={"action": "type", "password": True})
    s.sentinel.grant(pw, "hour")
    d = s.sentinel.evaluate(pw)
    assert d.verdict == "deny" and d.reason == "type passwords yourself"


async def test_after_outside_content_every_step_asks_once(cfg):
    s = Stack(cfg)
    s.sentinel.grant(act(run_id="r1"), "hour")
    assert s.sentinel.evaluate(act(run_id="r1")).verdict == "allow"
    d = s.sentinel.evaluate(act(run_id="r1", untrusted_seen=True))
    assert d.verdict == "ask" and d.options == ["once"]  # the earlier grant doesn't carry over


async def test_emergency_stop_denies_and_the_api_toggles_it(cfg):
    from wisp.app import create_app
    app = create_app(cfg)
    sentinel = app.state.sentinel
    with TestClient(app, headers={"X-Wisp": "1"}) as c:
        assert c.get("/api/computer").json() == {"stopped": False}
        sentinel.grant(act(), "hour")
        assert sentinel.evaluate(act()).verdict == "allow"
        assert TestClient(app).post("/api/computer/stop").status_code == 403  # needs the app's own header
        r = c.post("/api/computer/stop").json()
        assert r["stopped"] is True and r["denied"] == 0
        d = sentinel.evaluate(act())
        assert d.verdict == "deny" and "emergency stop" in d.reason  # before grants
        assert c.get("/api/computer").json() == {"stopped": True}
        assert any(e["kind"] == "settings" and "emergency stop" in e["summary"] for e in c.get("/api/activity").json())
        assert c.post("/api/computer/resume").json() == {"stopped": False}
        assert sentinel.evaluate(act()).verdict == "allow"
    with TestClient(create_app(cfg), headers={"X-Wisp": "1"}) as c2:  # the stop is persisted
        c2.post("/api/computer/stop")
    with TestClient(create_app(cfg), headers={"X-Wisp": "1"}) as c3:
        assert c3.get("/api/computer").json() == {"stopped": True}


async def test_stopping_denies_waiting_computer_approvals(cfg, desk):
    s = Stack(cfg, ScriptedBrain([calls(("computer_act", {"action": "open_app", "app": "notepad"})),
                                  lambda m: BrainReply("stopped: " + m[-1]["content"])]))
    await s.agent.send(s.main, "open notepad")
    ap = await s.pending_approval()
    assert ap["connector"] == "computer" and ap["target"] == "open the program “notepad”"
    assert s.sentinel.set_computer_stopped(True) == 1
    await s.idle()
    assert s.db.get("approvals", ap["id"])["status"] == "denied"
    assert "DENIED" in s.agent_texts()[-1] and not [c for c in desk if c[0] == "open_app"]


async def test_a_new_message_cancels_a_waiting_computer_step(cfg, desk):
    s = Stack(cfg, ScriptedBrain([calls(("computer_act", {"action": "key", "keys": "ctrl+s"})),
                                  lambda m: BrainReply("saw: " + next(x["content"] for x in m if x["role"] == "tool"))]))
    await s.agent.send(s.main, "save it")
    ap = await s.pending_approval()
    await s.agent.send(s.main, "wait, not yet")
    await s.wait_for(lambda: s.db.get("approvals", ap["id"])["status"] == "expired")
    await s.idle()
    assert not s.agent.parked and not [c for c in desk if c[0] == "press"]
    assert any("cancelled" in t for t in s.agent_texts())


# -- the tools ------------------------------------------------------------------------------------------
async def test_unknown_element_asks_for_a_look_first(cfg, desk):
    s = Stack(cfg)
    ctx = ctx_for(s)
    out = await s.agent.execute_tool(ctx, "computer_act", {"action": "click", "element": 3}, s.main)
    assert out == "ERROR: unknown element 3: call computer_look first"
    ctx.screen_items = WINDOW["items"]
    out = await s.agent.execute_tool(ctx, "computer_act", {"action": "click", "element": 9}, s.main)
    assert out.startswith("ERROR: unknown element 9")
    out = await s.agent.execute_tool(ctx, "computer_act", {"action": "click"}, s.main)
    assert out.startswith("ERROR: give an element id")
    out = await s.agent.execute_tool(ctx, "computer_act", {"action": "open_app", "app": "notepad & calc"}, s.main)
    assert out.startswith("ERROR: app must be a plain program name")
    assert not s.db.one("SELECT 1 FROM approvals") and desk == []  # nothing was asked, nothing touched


async def test_forty_actions_per_run_then_stop(cfg, desk):
    s = Stack(cfg)
    ctx = ctx_for(s, computer_actions=tools.COMPUTER_CAP - 1)
    s.sentinel.grant(Action("computer", "key", "write", target="press enter", run_id="run-1"), "run")
    out = await s.agent.execute_tool(ctx, "computer_act", {"action": "key", "keys": "enter"}, s.main)
    assert out.startswith("<untrusted") and "Done: press enter" in out and ctx.computer_actions == tools.COMPUTER_CAP
    assert ("press", "enter") in desk
    out = await s.agent.execute_tool(ctx, "computer_act", {"action": "key", "keys": "enter"}, s.main)
    assert out.startswith("ERROR: you have used 40 computer actions") and "Stop now" in out
    assert desk.count(("press", "enter")) == 1


async def test_look_lists_elements_and_act_targets_them_by_id(cfg, desk):
    s = Stack(cfg, ScriptedBrain([
        calls(("computer_look", {"question": "记事本开着吗？"})),
        calls(("computer_act", {"action": "click", "element": 1})),
        calls(("computer_act", {"action": "type", "element": 2, "text": "hunter2"})),
        lambda m: BrainReply("ok")]))
    s.db.brain = DemoBrain()  # the vision model (offline)
    await s.agent.send(s.main, "帮我保存")
    look = await s.pending_approval()
    assert look["connector"] == "screen" and look["options"] == ["once", "hour"]
    s.sentinel.decide(look["id"], True)
    click = await s.wait_for(lambda: s.db.one("SELECT * FROM approvals WHERE status='pending' AND connector='computer'"))
    assert click["target"] == "click “保存” (Button) in “无标题 - 记事本”" and click["options"] == ["once"]
    seen = [m for m in s.agent.brain.seen[-1] if m["role"] == "tool"][0]["content"]
    assert "[1] Button “保存” at 640,512" in seen and "[2] Edit “密码” at 300,200 (password field)" in seen
    assert "屏幕上是一个打开的窗口" in seen and seen.startswith("<untrusted")
    s.sentinel.decide(click["id"], True)
    await s.idle()
    assert desk[-2:] == [("click", 640, 512, "left", False), ("elements",)]
    assert not [c for c in desk if c[0] == "type_text"]  # the password field was refused by Sentinel
    assert s.db.one("SELECT 1 FROM activity WHERE kind='denied' AND summary LIKE '%type passwords yourself%'")
    t = s.db.get("threads", s.main)
    assert t["tainted"] == 1 and t["untrusted"] == 1


async def test_demo_brain_opens_notepad_and_types(cfg, desk):
    s = Stack(cfg)
    await s.agent.send(s.main, "open notepad and type X")
    first = await s.pending_approval()
    assert (first["method"], first["target"], first["options"]) == ("open_app", "open the program “notepad”",
                                                                    ["once", "run", "hour"])
    s.sentinel.decide(first["id"], True)
    second = await s.wait_for(lambda: s.db.one("SELECT * FROM approvals WHERE status='pending'"))
    assert second["target"] == "type “X” into the focused window" and second["options"] == ["once"]
    s.sentinel.decide(second["id"], True)
    await s.idle()
    assert [c for c in desk if c[0] != "elements"] == [("open_app", "notepad"), ("type_text", "X")]
    assert s.agent_texts()[-1] == "Opened Notepad and typed “X”."


async def test_demo_brain_in_chinese(cfg, desk):
    s = Stack(cfg)
    s.db.execute("UPDATE profile SET language='zh'")
    await s.agent.send(s.main, "打开记事本，写上测试")
    for _ in range(2):
        ap = await s.wait_for(lambda: s.db.one("SELECT * FROM approvals WHERE status='pending'"))
        s.sentinel.decide(ap["id"], True)
        await s.wait_for(lambda: s.db.get("approvals", ap["id"])["status"] != "pending")
    await s.idle()
    assert [c for c in desk if c[0] != "elements"] == [("open_app", "notepad"), ("type_text", "测试")]
    assert "已打开记事本" in s.agent_texts()[-1]


async def test_stopped_while_the_card_was_open_still_does_nothing(cfg, desk):
    s = Stack(cfg)
    ctx = ctx_for(s)
    s.sentinel.grant(Action("computer", "key", "write", target="press enter", run_id="run-1"), "run")
    s.db.execute("INSERT OR REPLACE INTO policies (connector, action_class, mode) VALUES ('computer', "
                 "'emergency_stop', 'deny')")
    out = await tools.h_computer_act(ctx, {"action": "key", "keys": "enter"})
    assert out.startswith("DENIED: computer control is stopped") and desk == []


def test_prompt_and_translations(cfg):
    s = Stack(cfg)
    prompt = s.agent.system_prompt()
    assert "computer_look first" in prompt and "Never type passwords" in prompt
    for en in ["Click “保存” (Button) in “无标题 - 记事本”", "Type “测试” into the focused window",
               "Press ctrl+s", "Open the program “notepad”", "Double-click the point 10,20 in “记事本”",
               "Scroll down 3 in “记事本”", "this uses your mouse and keyboard", "type passwords yourself",
               "computer control is stopped (emergency stop) — turn it back on in Settings",
               "Computer control: right-click “文件” (MenuItem) in “记事本”"]:
        out = _tr(en)
        assert out != en and not any(w in out.split() for w in ("the", "in", "into", "to")), (en, out)
