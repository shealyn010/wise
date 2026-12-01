"""Computer control: every step is the user's call, passwords are never typed, and the emergency stop wins.

Nothing here touches the real desktop: conftest makes wisp.computer._run refuse, and each test replaces the desktop
functions (elements, click, type_text, press, scroll, open_app) with recorders.
"""
import json
import os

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
WINDOW = {"window": "无标题 - 记事本", "hwnd": 4242, "pid": 777, "items": [
    {"id": 1, "type": "Button", "name": "保存", "x": 640, "y": 512, "password": False, "enabled": True},
    {"id": 2, "type": "Edit", "name": "密码", "x": 300, "y": 200, "password": True, "enabled": True},
    {"id": 3, "type": "Document", "name": "文本编辑器", "x": 500, "y": 400, "password": False, "enabled": True}]}


class Desk(list):
    """What the stand-ins were asked to do; .kw holds the keyword arguments (target window, control to verify)."""
    def __init__(self):
        super().__init__()
        self.kw = []
        self.screen = WINDOW


@pytest.fixture
def desk(monkeypatch):
    """Recorded stand-ins for every function that would touch the desktop."""
    log = Desk()

    def rec(entry, kw=None):
        log.append(entry)
        log.kw.append((entry[0], kw or {}))
    monkeypatch.setattr(computer, "elements", lambda: (rec(("elements",)), json.loads(json.dumps(log.screen)))[1])
    monkeypatch.setattr(computer, "click", lambda x, y, button="left", double=False, **kw:
                        rec(("click", x, y, button, double), kw))
    monkeypatch.setattr(computer, "type_text", lambda text, **kw: rec(("type_text", text), kw))
    monkeypatch.setattr(computer, "press", lambda keys, **kw: rec(("press", keys), kw))
    monkeypatch.setattr(computer, "scroll", lambda n, **kw: rec(("scroll", n), kw))
    monkeypatch.setattr(computer, "open_app", lambda name: rec(("open_app", name)))
    monkeypatch.setattr(vision, "capture_screen", lambda: PNG)
    return log


def act(method="click", target="click “保存” (Button) in “无标题 - 记事本”", **kw):
    params = kw.pop("params", {"action": method})
    return Action("computer", method, "write", target=target, purpose=target, params=params, **kw)


def ctx_for(s, **kw):
    return RunContext(s.db, s.bus, s.sentinel, s.cfg.workspace, "run-1", s.main, **kw)


def looked(ctx, screen=WINDOW):
    """As if computer_look had just listed this window."""
    ctx.screen_items, ctx.screen_window = json.loads(json.dumps(screen["items"])), screen["window"]
    ctx.screen_hwnd, ctx.screen_pid, ctx.screen_seen = screen["hwnd"], screen["pid"], tools._clock()
    return ctx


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
    assert computer.parse_elements("") == {"window": "", "hwnd": 0, "pid": 0, "items": []}
    assert computer.parse_elements(json.dumps({"window": "w", "hwnd": "12", "pid": 34}))["hwnd"] == 12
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
    script, env = computer.type_job(evil, hwnd=5, pid=6)
    assert "calc" not in script and env == {"WISP_CU_TEXT": evil}
    script, env = computer.open_job("notepad")
    assert "notepad" not in script and env == {"WISP_CU_APP": "notepad"}
    s = computer.keys_script("Ctrl+Shift+N", hwnd=5, pid=6)
    assert "@(17,16,78)" in s
    assert "[WispInput]::Click(10, 20, 8, 16, 2)" in computer.click_script("10", 20, "right", True, hwnd=5, pid=6)
    assert "[WispInput]::Scroll($pt[0], $pt[1], -3)" in computer.scroll_script(-3, hwnd=5, pid=6)
    for bad in ({"hwnd": "5; calc", "pid": 6}, {"hwnd": 5, "pid": None}):
        with pytest.raises((ValueError, TypeError)):
            computer.keys_script("enter", **bad)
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
    # Background tasks and goals: nobody watches the screen when a later run would reuse a grant.
    assert s.sentinel.evaluate(act(task_id=7)).options == ["once"]
    assert s.sentinel.evaluate(act(goal_id=3)).options == ["once"]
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
    s = Stack(cfg, ScriptedBrain([calls(("computer_act", {"action": "open_app", "app": "notepad"})),
                                  lambda m: BrainReply("saw: " + next(x["content"] for x in m if x["role"] == "tool"))]))
    await s.agent.send(s.main, "open notepad")
    ap = await s.pending_approval()
    await s.agent.send(s.main, "wait, not yet")
    await s.wait_for(lambda: s.db.get("approvals", ap["id"])["status"] == "expired")
    await s.idle()
    assert not s.agent.parked and not [c for c in desk if c[0] == "open_app"]
    assert any("cancelled" in t for t in s.agent_texts())


# -- the tools ------------------------------------------------------------------------------------------
async def test_unknown_element_asks_for_a_look_first(cfg, desk):
    s = Stack(cfg)
    ctx = ctx_for(s)
    out = await s.agent.execute_tool(ctx, "computer_act", {"action": "click", "element": 3}, s.main)
    assert out == "ERROR: unknown element 3: call computer_look first"
    for step in ({"action": "key", "keys": "enter"}, {"action": "type", "text": "hi"}, {"action": "scroll", "amount": 2},
                 {"action": "click", "x": 5, "y": 6}):  # no look yet: no window these could safely go to
        out = await s.agent.execute_tool(ctx, "computer_act", step, s.main)
        assert out == "ERROR: no window to act on yet: call computer_look first", (step, out)
    looked(ctx)
    out = await s.agent.execute_tool(ctx, "computer_act", {"action": "click", "element": 9}, s.main)
    assert out.startswith("ERROR: unknown element 9")
    out = await s.agent.execute_tool(ctx, "computer_act", {"action": "click"}, s.main)
    assert out.startswith("ERROR: give an element id")
    out = await s.agent.execute_tool(ctx, "computer_act", {"action": "open_app", "app": "notepad & calc"}, s.main)
    assert out.startswith("ERROR: app must be a plain program name")
    assert not s.db.one("SELECT 1 FROM approvals") and desk == []  # nothing was asked, nothing touched


async def test_forty_actions_per_run_then_stop(cfg, desk):
    s = Stack(cfg)
    ctx = looked(ctx_for(s, computer_actions=tools.COMPUTER_CAP - 1))
    s.sentinel.grant(Action("computer", "key", "write", target="press enter in the window “无标题 - 记事本”",
                            run_id="run-1"), "run")
    out = await s.agent.execute_tool(ctx, "computer_act", {"action": "key", "keys": "enter"}, s.main)
    assert out.startswith("<untrusted") and "Done: press enter in the window" in out
    assert ctx.computer_actions == tools.COMPUTER_CAP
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
    # Sent to the window the look listed, and only if “保存” (Button) is still the control at that spot.
    assert ("click", {"hwnd": 4242, "pid": 777, "name": "保存", "kind": "Button"}) in desk.kw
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
    assert second["target"] == "type “X” into the window “无标题 - 记事本”" and second["options"] == ["once"]
    s.sentinel.decide(second["id"], True)
    await s.idle()
    assert [c for c in desk if c[0] != "elements"] == [("open_app", "notepad"), ("type_text", "X")]
    assert ("type_text", {"hwnd": 4242, "pid": 777}) in desk.kw  # the window that opened, not whatever is in front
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
    ctx = looked(ctx_for(s))
    s.sentinel.grant(Action("computer", "key", "write", target="press enter in the window “无标题 - 记事本”",
                            run_id="run-1"), "run")
    s.db.execute("INSERT OR REPLACE INTO policies (connector, action_class, mode) VALUES ('computer', "
                 "'emergency_stop', 'deny')")
    out = await tools.h_computer_act(ctx, {"action": "key", "keys": "enter"})
    assert out.startswith("DENIED: computer control is stopped") and desk == []


def test_prompt_and_translations(cfg):
    s = Stack(cfg)
    prompt = s.agent.system_prompt()
    assert "computer_look first" in prompt and "Never type passwords" in prompt
    for en in ["Click “保存” (Button) in “无标题 - 记事本”", "Type “测试” into the window “记事本”",
               "Press ctrl+s in the window “记事本”", "Open the program “notepad”",
               "Double-click the point 10,20 in the window “记事本”", "Scroll down 3 in the window “记事本”",
               "Scroll up 2 in “列表” (ListItem) in “记事本”", "Type “好的⏎” into the window “微信” (⏎ presses Enter: 1)",
               "this uses your mouse and keyboard", "type passwords yourself",
               "computer control is stopped (emergency stop) — turn it back on in Settings",
               "Computer control: right-click “文件” (MenuItem) in “记事本”"]:
        out = _tr(en)
        assert out != en and not any(w in out.split() for w in ("the", "in", "into", "to")), (en, out)


# -- review fixes ---------------------------------------------------------------------------------------
async def test_the_card_shows_every_character_typed_and_a_grant_covers_only_that_text(cfg, desk):
    s = Stack(cfg)
    ctx = looked(ctx_for(s))
    head = "Thanks, I received the invoice and will process it today as discussed with the team. " * 2
    text = head + "\nRemove-Item -Recurse $HOME\\Documents\n"
    a = tools.computer_action(ctx, {"action": "type", "text": text})
    # Nothing cut off or squeezed, and every Enter press visible: the hidden tail can't ride along.
    assert "…" not in a.purpose and "Remove-Item -Recurse $HOME\\Documents⏎" in a.purpose
    assert a.purpose == ("Type “" + head + "⏎Remove-Item -Recurse $HOME\\Documents⏎” into the window "
                         "“无标题 - 记事本” (⏎ presses Enter: 2)")
    assert a.target == "t" + a.purpose[1:]  # the grant target is the full text too
    assert computer.shown_text("a\r\nb\tc") == "a⏎b⇥c"
    short = tools.computer_action(ctx, {"action": "type", "text": head})
    s.sentinel.grant(short, "hour")
    assert s.sentinel.evaluate(short).verdict == "allow"
    assert s.sentinel.evaluate(a).verdict == "ask"  # same first 160 characters, different text: not covered


def test_text_the_card_cant_show_faithfully_is_refused():
    for bad in ("a\u202eb", "a\x08b", "x\x1b[2J", "\x7f", "a⏎b", "tab⇥"):
        with pytest.raises(ValueError):
            computer.check_text(bad)
    assert computer.check_text("第一行\r\n第二行\t👍") == "第一行\r\n第二行\t👍"


def test_card_text_from_the_screen_is_never_translated():
    # "Settings" and "Stop now" are interface words; on a card they're what will really be typed or clicked.
    assert _tr("Type “Settings” into the window “Settings”") == "在 窗口“Settings” 输入“Settings”"
    out = _tr("Computer control: type “Stop now⏎” into “Stop now” (Button) in “Settings” (⏎ presses Enter: 1)")
    assert out == "操作电脑：在 窗口“Settings”里的“Stop now”（Button） 输入“Stop now⏎”（⏎ 处按回车，共 1 次）"
    assert _tr("Open the program “Settings”") == "打开程序“Settings”"


def test_every_step_brings_back_and_checks_its_window_first(monkeypatch):
    monkeypatch.setenv("WISP_DESKTOP_PID", "9001")
    assert computer.own_pids() == [os.getpid(), 9001]  # the server and the desktop app (pet, main window)
    k = computer.keys_script("enter", hwnd=4242, pid=777)
    assert k.index(f"[WispInput]::Activate(4242, 777, [int[]]@({os.getpid()},9001))") < k.index("[WispInput]::Keys(")
    t, _ = computer.type_job("x", hwnd=4242, pid=777)
    assert t.index("Activate(4242, 777") < t.index("IsPassword") < t.index("[WispInput]::Type(")
    c = computer.click_script(10, 20, hwnd=4242, pid=777, verify=True)
    uia = "AutomationElement]::FromPoint"
    assert (c.index("Activate(4242, 777") < c.index("[WispInput]::Point(10, 20, 777") < c.index(uia)
            < c.index("[WispInput]::Click("))
    assert "System.Windows.Point(10, 20)" in c and "$env:WISP_CU_NAME" in c
    assert uia not in computer.click_script(10, 20, hwnd=4242, pid=777)  # x,y fallback: program check only
    sc = computer.scroll_script(2, hwnd=4242, pid=777)  # the wheel goes under the cursor: move it onto the target
    assert "Center(4242)" in sc and sc.index("Point($pt[0], $pt[1], 777") < sc.index("Scroll($pt[0], $pt[1], 2)")
    assert "$pt = @(5, 6)" in computer.scroll_script(2, hwnd=4242, pid=777, x=5, y=6)
    assert "[WispInput]::Target([int[]]@(__OWN__))" in computer.ELEMENTS_PS  # never lists Wisp's own windows
    for f in (lambda: computer.keys_script("enter"), lambda: computer.type_job("x", hwnd=1)):
        with pytest.raises(ValueError, match="computer_look"):
            f()


class _Done:
    def __init__(self, code):
        self.returncode, self.stdout = code, b""


def test_scripts_get_a_minimal_environment_and_exit_codes_mean_refusals(monkeypatch):
    seen, code = [], [0]
    monkeypatch.setattr(computer.os, "name", "nt")
    monkeypatch.setattr(computer, "_run", REAL_RUN)
    for k in ("WISP_LLM_API_KEY", "DEEPSEEK_API_KEY", "GITHUB_TOKEN", "WISP_DATA_DIR"):
        monkeypatch.setenv(k, "do-not-pass")
    monkeypatch.setattr(computer.subprocess, "run", lambda args, **kw: (seen.append(kw["env"]), _Done(code[0]))[1])
    computer.type_text("hi", hwnd=1, pid=2)
    computer.click(1, 2, hwnd=1, pid=2, name="保存", kind="Button")
    for env in seen:
        assert "do-not-pass" not in env.values(), sorted(env)
        assert all(k.upper() in computer.CHILD_ENV or k.startswith("WISP_CU_") for k in env)
    assert seen[0]["WISP_CU_TEXT"] == "hi" and seen[1]["WISP_CU_NAME"] == "保存" and seen[1]["WISP_CU_TYPE"] == "Button"
    assert any(k.upper() == "SYSTEMROOT" for k in seen[0])
    for rc, exc in ((3, computer.PasswordFieldError), (4, computer.OwnWindowError), (5, computer.ScreenChangedError),
                    (6, computer.ScreenChangedError), (1, RuntimeError)):
        code[0] = rc
        with pytest.raises(exc):
            computer.press("enter", hwnd=1, pid=2)


async def test_a_step_that_would_land_elsewhere_does_nothing(cfg, desk, monkeypatch):
    s = Stack(cfg)
    ctx = looked(ctx_for(s))

    def own(*a, **k):
        raise computer.OwnWindowError("that is one of Wisp's own windows")
    monkeypatch.setattr(computer, "press", own)
    out = await tools.h_computer_act(ctx, {"action": "key", "keys": "enter"})
    assert out.startswith("DENIED: Wisp never operates its own windows") and ctx.screen_hwnd == 0
    looked(ctx)

    def swapped(*a, **k):
        raise computer.ScreenChangedError("the control at that spot is no longer the one you chose")
    monkeypatch.setattr(computer, "click", swapped)
    out = await tools.h_computer_act(ctx, {"action": "click", "element": 1})
    assert out.startswith("ERROR: the control at that spot") and out.endswith("call computer_look again.")
    out = await tools.h_computer_act(ctx, {"action": "click", "element": 1})
    assert out == "ERROR: no window to act on yet: call computer_look first"  # a new look is required
    assert not [c for c in desk if c[0] == "elements"]


async def test_a_look_goes_stale(cfg, desk, monkeypatch):
    s = Stack(cfg)
    ctx = looked(ctx_for(s))
    monkeypatch.setattr(tools, "_clock", lambda: ctx.screen_seen + tools.COMPUTER_FRESH + 60)
    out = await s.agent.execute_tool(ctx, "computer_act", {"action": "key", "keys": "enter"}, s.main)
    assert out.startswith("ERROR: the last look was 11 minutes ago") and not s.db.one("SELECT 1 FROM approvals")
    assert desk == []


async def test_only_wisp_windows_open_means_nothing_to_operate(cfg, desk):
    s = Stack(cfg)
    ctx = looked(ctx_for(s))
    desk.screen = {"window": "", "hwnd": 0, "pid": 0, "items": []}
    _, listing = await tools._computer_elements(ctx)
    assert "only Wisp's own windows" in listing and (ctx.screen_hwnd, ctx.screen_items) == (0, [])
    out = await tools.h_computer_act(ctx, {"action": "key", "keys": "enter"})
    assert out.startswith("ERROR: no window to act on yet") and not [c for c in desk if c[0] == "press"]


async def test_keys_and_scrolls_name_their_window_and_go_there(cfg, desk):
    s = Stack(cfg)
    ctx = looked(ctx_for(s))
    assert tools.computer_plan(ctx, {"action": "key", "keys": "ctrl+s"})["desc"] == \
        "press ctrl+s in the window “无标题 - 记事本”"
    assert tools.computer_plan(ctx, {"action": "scroll", "amount": 3, "element": 3})["desc"] == \
        "scroll up 3 in “文本编辑器” (Document) in “无标题 - 记事本”"
    await tools.h_computer_act(ctx, {"action": "scroll", "amount": -2})
    await tools.h_computer_act(ctx, {"action": "scroll", "amount": 3, "element": 3})
    assert [kw for name, kw in desk.kw if name == "scroll"] == [
        {"hwnd": 4242, "pid": 777, "x": None, "y": None}, {"hwnd": 4242, "pid": 777, "x": 500, "y": 400}]


async def test_open_app_waits_for_the_new_window(cfg, desk, monkeypatch):
    s = Stack(cfg)
    ctx = looked(ctx_for(s))
    screens = [WINDOW, WINDOW, {**WINDOW, "hwnd": 5151, "window": "无标题 - 记事本 (2)"}]
    monkeypatch.setattr(computer, "elements", lambda: screens.pop(0) if len(screens) > 1 else screens[0])
    out = await tools.h_computer_act(ctx, {"action": "open_app", "app": "notepad"})
    assert ctx.screen_hwnd == 5151 and "“无标题 - 记事本 (2)”" in out
    # Without an earlier look, the window in front before opening is noted first, so it isn't mistaken for the new one.
    ctx = ctx_for(s)
    screens[:] = [WINDOW, WINDOW, WINDOW, {**WINDOW, "hwnd": 6262, "window": "计算器"}]
    out = await tools.h_computer_act(ctx, {"action": "open_app", "app": "calc"})
    assert ctx.screen_hwnd == 6262 and "“计算器”" in out


async def test_background_computer_steps_are_one_at_a_time(cfg):
    s = Stack(cfg)
    for owner in ({"task_id": 4}, {"goal_id": 5}):
        d = s.sentinel.evaluate(act(**owner))
        assert d.verdict == "ask" and d.options == ["once"]


async def test_one_desktop_one_run_at_a_time(monkeypatch):
    from wisp import computer as CMP
    monkeypatch.setitem(CMP._lease, "owner", None)
    assert await CMP.acquire_desktop("run-a", "a chat")
    assert await CMP.acquire_desktop("run-a")  # the holder keeps going
    assert not await CMP.acquire_desktop("run-b", wait=0.3)  # another run waits, then gives up
    assert CMP.desktop_holder() == "a chat"
    CMP.release_desktop("run-b")  # only the holder can release
    assert CMP._lease["owner"] == "run-a"
    CMP.release_desktop("run-a")
    assert await CMP.acquire_desktop("run-b", wait=0.3)
    CMP._lease["last"] -= CMP.LEASE_IDLE + 1  # the holder went idle: the desktop is free again
    assert await CMP.acquire_desktop("run-c", wait=0.3)
    CMP.release_desktop("run-c")


async def test_busy_desktop_is_reported_to_the_model(cfg, monkeypatch):
    from wisp import computer as CMP
    from wisp import tools as T
    from conftest import Stack
    s = Stack(cfg)
    monkeypatch.setitem(CMP._lease, "owner", "someone-else")
    monkeypatch.setitem(CMP._lease, "label", "“PortWatch”")
    monkeypatch.setitem(CMP._lease, "last", __import__("time").monotonic())
    monkeypatch.setattr(CMP, "LEASE_WAIT", 0.2)
    ctx = T.RunContext(s.db, s.bus, s.sentinel, cfg.workspace, "run-x", s.main)
    out = await T.h_computer_look(ctx, {"question": "x"})
    assert out.startswith("ERROR: the desktop is in use by “PortWatch”")
