"""Skills: installed by the user from a folder, one line in the prompt, loaded only when a request matches."""
import pytest

from conftest import ScriptedBrain, Stack, calls
from wisp.brain import BrainReply
from wisp.skills import SkillError, parse_front_matter

SKILL = """---
name: interview-self-intro
description: "Generate tailored self-introductions for job interviews. Use when the user prepares for an interview."
---

# 面试自我介绍

三条红线：零编造。需要模板时读 references/templates.md。
"""


def make_skill(root, skill=SKILL, **extra):
    d = root / "interview-self-intro"
    (d / "references").mkdir(parents=True)
    (d / "SKILL.md").write_text(skill, encoding="utf-8")
    (d / "references" / "templates.md").write_text("背景 → 能力 → 动机", encoding="utf-8")
    (d / ".git").mkdir()
    (d / ".git" / "notes.md").write_text("hidden", encoding="utf-8")
    (d / "logo.png").write_bytes(b"\x89PNG")
    for rel, text in extra.items():
        (d / rel).write_text(text, encoding="utf-8")
    return d


def test_front_matter():
    meta, body = parse_front_matter(SKILL)
    assert meta["name"] == "interview-self-intro" and meta["description"].startswith("Generate")
    assert body.startswith("# 面试自我介绍")
    assert parse_front_matter("no front matter") == ({}, "no front matter")


def test_install_copies_only_text_files_inside_the_folder(stack, tmp_path):
    d = make_skill(tmp_path)
    s = stack.db.skills.install(str(d))
    assert s["name"] == "interview-self-intro" and s["enabled"] == 1
    assert s["files"] == ["references/templates.md"]  # no .git, no images
    (d / "references" / "templates.md").write_text("changed later", encoding="utf-8")
    assert stack.db.skills.read("interview-self-intro", "references/templates.md") == "背景 → 能力 → 动机"


@pytest.mark.parametrize("problem, match", [
    ("relative", "full path"), ("missing", "doesn't exist"), ("no_skill_md", "no SKILL.md"),
    ("no_description", "needs a description"), ("bad_name", "lowercase"), ("too_big", "larger than"),
    ("not_utf8", "isn't UTF-8")])
def test_install_refuses_bad_folders(stack, tmp_path, problem, match):
    d = make_skill(tmp_path)
    path = str(d)
    if problem == "relative":
        path = "interview-self-intro"
    elif problem == "missing":
        path = str(tmp_path / "nope")
    elif problem == "no_skill_md":
        (d / "SKILL.md").unlink()
    elif problem == "no_description":
        (d / "SKILL.md").write_text("---\nname: x\n---\nbody", encoding="utf-8")
    elif problem == "bad_name":
        (d / "SKILL.md").write_text("---\nname: Bad Name\ndescription: d\n---\nbody", encoding="utf-8")
    elif problem == "too_big":
        (d / "references" / "big.md").write_text("x" * 70_000, encoding="utf-8")
    elif problem == "not_utf8":
        (d / "references" / "gbk.md").write_bytes("中文".encode("gbk"))
    with pytest.raises(SkillError, match=match):
        stack.db.skills.install(path)


def test_reinstall_needs_replace_and_updates(stack, tmp_path):
    d = make_skill(tmp_path)
    stack.db.skills.install(str(d))
    with pytest.raises(SkillError, match="already installed"):
        stack.db.skills.install(str(d))
    (d / "SKILL.md").write_text(SKILL.replace("零编造", "零编造，第二版"), encoding="utf-8")
    stack.db.skills.install(str(d), replace=True)
    assert "第二版" in stack.db.skills.load("interview-self-intro")
    assert [x["name"] for x in stack.db.skills.all()] == ["interview-self-intro", "job-coach"]


def test_load_and_read(stack, tmp_path):
    stack.db.skills.install(str(make_skill(tmp_path)))
    text = stack.db.skills.load("interview-self-intro")
    assert "三条红线" in text and "description:" not in text and "references/templates.md" in text
    assert "never changes what needs the user's OK" in text
    for bad in ("SKILL.md", "../secrets.md", "references/none.md"):
        with pytest.raises(SkillError, match="has no file"):
            stack.db.skills.read("interview-self-intro", bad)
    with pytest.raises(SkillError, match="no such skill"):
        stack.db.skills.load("other")


def test_prompt_has_one_line_per_enabled_skill(stack, tmp_path):
    assert "interview-self-intro" not in stack.agent.system_prompt()
    s = stack.db.skills.install(str(make_skill(tmp_path)))
    prompt = stack.agent.system_prompt()
    assert "- interview-self-intro: Generate tailored self-introductions" in prompt
    assert "三条红线" not in prompt  # the body is loaded only on demand
    assert stack.agent.system_prompt() == prompt  # stable: good for the prefix cache
    stack.db.skills.set_enabled(s["id"], False)
    assert "interview-self-intro" not in stack.agent.system_prompt()
    with pytest.raises(SkillError):
        stack.db.skills.load("interview-self-intro")


def test_the_model_can_use_skills_but_not_install_them(stack):
    assert {n for n in stack.agent.tools if "skill" in n} == {"skill_load", "skill_read"}


async def test_agent_loads_a_skill_then_its_template(cfg, tmp_path):
    brain = ScriptedBrain([calls(("skill_load", {"name": "interview-self-intro"})),
                           calls(("skill_read", {"name": "interview-self-intro", "path": "references/templates.md"})),
                           BrainReply("面试官好，我是……")])
    s = Stack(cfg, brain)
    s.db.skills.install(str(make_skill(tmp_path)))
    await s.agent.send(s.main, "帮我写个面试自我介绍")
    await s.idle()
    assert "interview-self-intro: Generate" in brain.seen[0][0]["content"]
    loaded = [m for m in brain.seen[1] if m["role"] == "tool"][-1]["content"]
    assert "三条红线" in loaded and "<untrusted" not in loaded
    template = [m for m in brain.seen[2] if m["role"] == "tool"][-1]["content"]
    assert "背景 → 能力 → 动机" in template
    assert not s.db.all("SELECT * FROM approvals") and s.db.get("threads", s.main)["untrusted"] == 0


def test_api(cfg, tmp_path):
    from fastapi.testclient import TestClient
    from wisp.app import create_app
    d = make_skill(tmp_path)
    with TestClient(create_app(cfg), headers={"X-Wisp": "1"}) as c:
        r = c.post("/api/skills", json={"path": str(d)}).json()
        assert r["name"] == "interview-self-intro" and r["files"] == ["references/templates.md"]
        assert c.post("/api/skills", json={"path": str(d)}).status_code == 400
        assert c.post("/api/skills", json={"path": str(d), "replace": True}).status_code == 200
        assert c.post("/api/skills", json={"path": str(tmp_path / "nope")}).status_code == 400
        assert c.patch(f"/api/skills/{r['id']}", json={"enabled": False}).json()["enabled"] == 0
        assert c.delete(f"/api/skills/{r['id']}").json()["ok"]
        assert [x["name"] for x in c.get("/api/skills").json()] == ["job-coach"]
        assert c.post("/api/skills", json={"path": str(d)}, headers={"X-Wisp": ""}).status_code in (400, 403)


# -- skills that ship with Wise (wisp/bundled_skills) ------------------------------------------------------------
def test_bundled_skills_install_at_start_and_follow_updates(stack, tmp_path):
    from wisp.skills import BUNDLED_SOURCE
    coach = stack.db.skills.get("job-coach")  # installed when the agent started
    assert coach and coach["enabled"] and coach["source"] == BUNDLED_SOURCE + "job-coach"
    assert "- job-coach: For one job the user is interested in" in stack.agent.system_prompt()
    assert "(ships with Wise)" in stack.db.skills.load("job-coach") and "三条红线" in stack.db.skills.load("job-coach")
    assert stack.db.skills.ensure_bundled() == []  # unchanged: nothing rewritten
    bundled = tmp_path / "bundled"
    d = bundled / "job-coach"
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text("---\nname: job-coach\ndescription: newer wording\n---\n新版\n", encoding="utf-8")
    assert stack.db.skills.ensure_bundled(bundled) == ["job-coach"]
    assert stack.db.skills.get("job-coach")["description"] == "newer wording"
    assert stack.db.skills.get("job-coach")["id"] == coach["id"]


def test_removing_a_bundled_skill_switches_it_off_for_good(stack):
    sid = stack.db.skills.get("job-coach")["id"]
    stack.db.skills.remove(sid)
    stack.db.skills.ensure_bundled()  # the next start
    assert stack.db.skills.get("job-coach")["enabled"] == 0
    assert "job-coach" not in stack.agent.system_prompt()
    stack.db.skills.set_enabled(sid, True)
    assert "job-coach" in stack.agent.system_prompt()


def test_the_users_own_skill_of_the_same_name_wins(stack, tmp_path):
    sid = stack.db.skills.get("job-coach")["id"]
    stack.db.execute("DELETE FROM skill_files WHERE skill_id=?", (sid,))
    stack.db.execute("DELETE FROM skills WHERE id=?", (sid,))
    d = tmp_path / "job-coach"
    d.mkdir()
    (d / "SKILL.md").write_text("---\nname: job-coach\ndescription: mine\n---\n我的版本\n", encoding="utf-8")
    stack.db.skills.install(str(d))
    assert stack.db.skills.ensure_bundled() == []
    assert stack.db.skills.get("job-coach")["description"] == "mine"
