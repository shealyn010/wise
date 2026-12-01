import json
import re
from pathlib import Path

WEB = Path(__file__).resolve().parent.parent / "web"
ZH = json.loads((WEB / "i18n" / "zh.json").read_text(encoding="utf-8"))
CJK = re.compile(r"[一-鿿]")

MUST = ["Chat", "Feed", "Goals", "Ideas", "Library", "Connections", "Settings", "New side chat", "New space",
        "Generate", "Save prompt", "Discuss", "Hide", "Why am I seeing this?", "Let's do it", "Archive", "Pin",
        "Unpin", "Allow once", "Always allow", "Deny", "Activity", "Approvals", "Cancel", "Create", "Delete",
        "Triage my inbox", "Main conversation", "Feed prompt saved", "Your feed prompt", "Idle"]


def test_shape():
    assert isinstance(ZH["strings"], dict) and isinstance(ZH["patterns"], list)


def test_required_strings_are_translated():
    missing = [k for k in MUST if k not in ZH["strings"]]
    assert not missing, missing


def test_every_value_is_chinese_and_keys_are_clean():
    for k, v in ZH["strings"].items():
        assert k and k == k.strip(), repr(k)
        assert CJK.search(v), (k, v)
        assert "${" not in k and "${" not in v


def test_patterns_compile_and_apply():
    def apply(text):
        for pat, rep in ZH["patterns"]:
            m = re.fullmatch(pat, text)
            if m:
                return re.sub(r"\$(\d)", lambda g: m.group(int(g.group(1))), rep)
        return None

    for pat, rep in ZH["patterns"]:
        re.compile(pat)
        assert CJK.search(rep), rep
    out = apply("3 actions waiting for your approval")
    assert out and "3" in out and CJK.search(out)
    out = apply("From your background task “Watch my inbox”")
    assert out and "Watch my inbox" in out and CJK.search(out)


def test_engine_skips_chat_content():
    js = (WEB / "i18n.js").read_text(encoding="utf-8")
    assert ".msg" in js and "textarea" in js
    assert 'import { setLang } from "./i18n.js"' in (WEB / "app.js").read_text(encoding="utf-8")


def test_language_setting_and_chinese_prompt(cfg):
    from fastapi.testclient import TestClient

    from wisp.app import create_app
    app = create_app(cfg)
    with TestClient(app, headers={"X-Wisp": "1"}) as c:
        assert c.get("/api/state").json()["profile"]["language"] == "en"
        assert "简体中文" not in app.state.agent.system_prompt()
        assert c.put("/api/profile", json={"language": "fr"}).status_code == 400
        assert c.put("/api/profile", json={"language": "zh"}).json()["language"] == "zh"
        p = app.state.agent.system_prompt(background=True)
        assert "简体中文" in p and "NOTHING NEW" in p
        assert c.get("/static/i18n/zh.json").status_code == 200
        assert "javascript" in c.get("/static/i18n.js").headers["content-type"]


def test_static_files_revalidate(cfg):
    from fastapi.testclient import TestClient

    from wisp.app import create_app
    with TestClient(create_app(cfg)) as c:
        assert c.get("/static/i18n.js").headers["cache-control"] == "no-cache"
        assert c.get("/").headers["cache-control"] == "no-cache"


def _tr(text, depth=0):
    """Same algorithm as web/i18n.js: exact entry, else first pattern; captures are translated recursively, except
    $!N captures, which are kept exactly as they are."""
    key = text.strip()
    if key in ZH["strings"]:
        return ZH["strings"][key]
    if depth < 4:
        for pat, rep in ZH["patterns"]:
            m = re.fullmatch(pat, key)
            if m:
                def fill(g):
                    v = m.group(int(g.group(2))) or ""
                    return v if g.group(1) else _tr(v, depth + 1)
                return re.sub(r"\$(!?)(\d)", fill, rep)
    return text


def test_fixed_server_text_is_translated():
    for en in ["Stopped. Pending actions were cancelled.",
               "Your goal “跑步” paused: Its wake-up budget (30) is used up. Raise it on the Goals page to continue.",
               "Okay, I won't: Add a to-do: “交报告” (due 2026-12-01)",
               "this conversation has read outside content (email or web), so lasting changes to memory, tasks and goals need your OK",
               "Change your avatar to #3", "you already replied to that email", "Tracking: Check-in: Run (every week)",
               "What Juniper is tracking for you, and the plan to get there. Tick steps off here or talk them through in chat.",
               "Talk to Juniper · /pro for the stronger model", "Updated 5m ago", "to-do not found"]:
        out = _tr(en)
        assert CJK.search(out) and not re.search(r"\b(the|your|you|is|to|for|and)\b", out), (en, out)


def test_notices_are_opted_in_but_chat_text_is_not():
    js = (WEB / "i18n.js").read_text(encoding="utf-8")
    app = (WEB / "app.js").read_text(encoding="utf-8")
    assert "[data-i18n]" in js and 'class="msg notice" data-i18n' in app and 'class="via" data-i18n' in app
