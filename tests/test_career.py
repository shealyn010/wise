"""The job pool (wisp/career.py): dedupe, re-checking postings, pushing each job once, and who may change what."""
import asyncio
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from conftest import ScriptedBrain, Stack, calls
from wisp import career, proactive
from wisp.brain import BrainReply
from wisp.tools import RunContext, create_goal

JD = """岗位职责：\n1. 参与 AI Agent 平台的后端开发，负责工具调用与工作流编排\n2. 设计 MCP 工具适配层，处理参数校验、权限与超时\n任职要求：\n1. 熟悉 Python 与 FastAPI，了解异步编程\n2. 有大模型应用或 Agent 项目经验者优先"""
JD_NEW = """岗位职责：\n1. 负责推荐系统的特征工程与离线训练流水线\n2. 维护 Spark 数据任务与模型上线流程\n任职要求：\n1. 硕士及以上学历，熟悉机器学习算法\n2. 有大规模分布式训练经验"""


@pytest.fixture
def site():
    pages = {}

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            status, html = pages.get(self.path, (404, "<html><body>Not found</body></html>"))
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(html.encode())

        def log_message(self, *a):
            pass
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}"
    yield base, pages
    srv.shutdown()
    srv.server_close()


def setup(cfg, brain=None):
    cfg.allow_private_egress = True
    s = Stack(cfg, brain)
    return s, RunContext(s.db, s.bus, s.sentinel, cfg.workspace, "job-test", s.main)


def page(jd: str) -> str:
    return "<html><body><h1>AI Agent 开发实习生</h1>" + "".join(f"<p>{ln}</p>" for ln in jd.splitlines()) + "</body></html>"


async def test_the_same_job_from_two_sites_is_one_job(cfg):
    s, ctx = setup(cfg)
    first = await s.agent.execute_tool(ctx, "job_save", {"company": "地平线", "title": "AI Agent 开发实习生",
                                                         "city": "北京", "url": "https://a.example/1", "jd": JD}, s.main)
    again = await s.agent.execute_tool(ctx, "job_save", {"company": " 地平线", "title": "AI Agent开发实习生",
                                                         "city": "北京", "url": "https://b.example/9", "jd": JD}, s.main)
    assert first == "Saved job #1 (new)."
    assert "Already saved as #1" in again and "also posted at https://b.example/9" in again
    assert s.db.one("SELECT COUNT(*) n FROM jobs")["n"] == 1
    assert s.db.get("jobs", 1)["other_urls"] == "https://b.example/9"
    changed = await s.agent.execute_tool(ctx, "job_save", {"company": "地平线", "title": "AI Agent 开发实习生",
                                                           "city": "北京", "jd": JD_NEW}, s.main)
    assert "the JD changed" in changed and s.db.get("jobs", 1)["changed_at"]
    kinds = [e["kind"] for e in s.db.all("SELECT kind FROM job_events ORDER BY id")]
    assert kinds == ["saved", "duplicate", "jd_changed"]


async def test_saving_a_posting_after_reading_the_web_needs_no_ok_but_a_decision_does(cfg):
    """A posting is labelled data; a status or a reason steers later runs, so after outside content it is asked."""
    s, ctx = setup(cfg)
    ctx.untrusted_seen = True
    tools = s.agent.tools
    save = tools["job_save"].action(ctx, {"company": "A", "title": "B"})
    upd = tools["job_update"].action(ctx, {"ids": [1], "status": "declined", "reason": "x"})
    assert s.sentinel.evaluate(save).verdict == "allow"
    decision = s.sentinel.evaluate(upd)
    assert decision.verdict == "ask" and decision.options == ["once"]
    out = await s.agent.execute_tool(ctx, "job_save", {"company": "A", "title": "B"}, s.main)
    assert out == "Saved job #1 (new)." and s.db.get("jobs", 1)["untrusted"] == 1


async def test_check_closes_taken_down_jobs_and_flags_a_changed_jd(cfg, site):
    base, pages = site
    s, ctx = setup(cfg)
    for n, title in enumerate(["Gone", "Says closed", "Rewritten", "Same"], 1):
        await s.agent.execute_tool(ctx, "job_save", {"company": "C", "title": title, "url": f"{base}/{n}", "jd": JD},
                                   s.main)
    pages.update({"/2": (200, "<html><body><p>该职位已下线</p></body></html>"), "/3": (200, page(JD_NEW)),
                  "/4": (200, page(JD))})
    out = await s.agent.execute_tool(ctx, "job_check", {}, s.main)
    assert out.startswith("<untrusted ")
    assert "#1 C · Gone: CLOSED (HTTP 404)" in out and "#2 C · Says closed: CLOSED (HTTP 200)" in out
    assert "#3 C · Rewritten: open, but the JD looks CHANGED (0%" in out and "#4 C · Same: still open" in out
    assert [r["status"] for r in s.db.all("SELECT status FROM jobs ORDER BY id")] == ["closed", "closed", "new", "new"]
    # Checked again with nothing new: the change isn't reported twice, closed jobs aren't fetched again.
    again = await s.agent.execute_tool(ctx, "job_check", {}, s.main)
    assert "CHANGED" not in again and "#1" not in again
    # Seen again on a repost site: stale listings don't bring a taken-down job back.
    back = await s.agent.execute_tool(ctx, "job_save", {"company": "C", "title": "Gone", "url": "https://r.example/1"},
                                      s.main)
    assert "stays closed" in back and s.db.get("jobs", 1)["status"] == "closed"


async def test_a_page_that_cant_be_read_changes_nothing(cfg, site):
    base, pages = site
    s, ctx = setup(cfg)
    await s.agent.execute_tool(ctx, "job_save", {"company": "C", "title": "T", "url": f"{base}/x", "jd": JD}, s.main)
    pages["/x"] = (503, "busy")
    out = await s.agent.execute_tool(ctx, "job_check", {}, s.main)
    assert "HTTP 503, couldn't tell" in out and s.db.get("jobs", 1)["status"] == "new"


async def test_list_shows_unpushed_jobs_and_the_users_reasons(cfg):
    s, ctx = setup(cfg)
    for t in ("Agent 实习", "Java 后端", "算法研究"):
        await s.agent.execute_tool(ctx, "job_save", {"company": "D", "title": t}, s.main)
    await s.agent.execute_tool(ctx, "job_update", {"ids": [3], "status": "declined", "reason": "要求硕士"}, s.main)
    s.db.update("jobs", 1, pushed_at=s.db.clock.now())
    out = await s.agent.execute_tool(ctx, "job_list", {"unpushed": True}, s.main)
    assert "#2 D · Java 后端" in out and "#1 " not in out and "#3 D · 算法研究 [declined]" not in out
    assert "- D · 算法研究: 要求硕士" in out and out.startswith("<untrusted ")


@pytest.mark.parametrize("args", [{"company": "", "title": "x"}, {"company": "A", "title": "B", "url": "ftp://x"},
                                  {"company": "A"}])
async def test_bad_job_arguments_save_nothing(cfg, args):
    s, ctx = setup(cfg)
    out = await s.agent.execute_tool(ctx, "job_save", args, s.main)
    assert out.startswith("ERROR") and s.db.one("SELECT COUNT(*) n FROM jobs")["n"] == 0


async def test_push_reaches_the_user_once_and_only_from_a_goal_run(cfg):
    s, ctx = setup(cfg)
    assert (await s.agent.execute_tool(ctx, "job_push", {"ids": [1], "text": "x"}, s.main)).startswith(
        ("ERROR", "DENIED"))
    for t in ("Agent 实习", "Python 后端", "已关闭"):
        await s.agent.execute_tool(ctx, "job_save", {"company": "E", "title": t, "url": f"https://e.example/{t}"},
                                   s.main)
    s.db.update("jobs", 3, status="closed")
    proactive.put(s.db, {"window": ["00:00", "00:00"]})
    first = calls(("job_list", {"unpushed": True}),
                  ("job_push", {"ids": [1, 2, 3], "text": "两个和你的 Agent 项目对口的实习"}),
                  ("goal_schedule_wake", {"when": "+1d"}))
    second = calls(("job_push", {"ids": [1], "text": "again"}), ("goal_schedule_wake", {"when": "+1d"}))
    s2 = Stack(cfg, ScriptedBrain([first, BrainReply("ok"), second, BrainReply("ok")]))
    s2.db.update("jobs", 3, status="closed")
    gid = create_goal(s2.db, "帮我找 AI Agent 实习", ["look"], ongoing=True)
    s2.db.update("goals", gid, autopilot=1, next_wake_at=s2.db.clock.now())
    await asyncio.wait_for(s2.scheduler.run_due(), 20)
    pushed = s2.db.all("SELECT id FROM jobs WHERE pushed_at IS NOT NULL ORDER BY id")
    assert [r["id"] for r in pushed] == [1, 2]
    sent = s2.db.one("SELECT artifact FROM handoffs WHERE origin='goal'")["artifact"]
    assert "#1 E · Agent 实习" in sent and "https://e.example/Python 后端" in sent and "已关闭" not in sent
    outs = [r["output"] for r in s2.db.all("SELECT output FROM spans WHERE name='job_push' ORDER BY id")]
    assert outs[0].startswith("DENIED") and "Not pushed: #3: it is closed" in outs[1]
    s2.db.update("goals", gid, next_wake_at=s2.db.clock.now())
    await asyncio.wait_for(s2.scheduler.run_due(), 20)
    again = s2.db.all("SELECT output FROM spans WHERE name='job_push' ORDER BY id")[-1]["output"]
    assert "nothing to push" in again and "already pushed" in again
    assert s2.db.one("SELECT COUNT(*) n FROM handoffs WHERE origin='goal'")["n"] == 1


def test_dedupe_key_ignores_spacing_and_punctuation():
    assert career.key("字节跳动", "AI Agent 实习（TikTok）", "深圳") == career.key("字节跳动 ", "AI Agent实习(TikTok)", "深圳")
    assert career.key("A", "B", "深圳") != career.key("A", "B", "广州")


async def test_the_postings_own_link_replaces_the_list_page_and_a_closed_text_closes(cfg):
    """Real run (2026-12-09): the model saved the list page as the link, so job_check never saw the posting go."""
    s, ctx = setup(cfg)
    await s.agent.execute_tool(ctx, "job_save", {"company": "F", "title": "Agent 实习", "url": "https://h.example/jobs"},
                               s.main)
    out = await s.agent.execute_tool(ctx, "job_save", {"company": "F", "title": "Agent 实习",
                                                       "url": "https://h.example/jobs/1"}, s.main)
    assert "its link is now the posting itself" in out
    j = s.db.get("jobs", 1)
    assert j["url"] == "https://h.example/jobs/1" and j["other_urls"] == ""
    out = await s.agent.execute_tool(ctx, "job_save", {"company": "F", "title": "Agent 实习",
                                                       "jd": "地平线 · AI Agent 实习\n该职位已下线"}, s.main)
    assert "closed, won't be pushed" in out and s.db.get("jobs", 1)["status"] == "closed"
    new = await s.agent.execute_tool(ctx, "job_save", {"company": "G", "title": "T", "jd": "职位已关闭"}, s.main)
    assert "closed: the posting says" in new


async def test_detail_shows_one_job_in_full_for_the_greeting_and_the_plan(cfg):
    s, ctx = setup(cfg)
    jd = "岗位职责：\n负责 Agent 应用开发\n任职要求：\n熟悉 LangGraph 或同类框架\n有 RAG 项目经验者优先\n" * 3
    await s.agent.execute_tool(ctx, "job_save", {"company": "某科技", "title": "AI 应用开发实习", "city": "广州",
                                                 "url": "https://example.com/job/1", "jd": jd}, s.main)
    await s.agent.execute_tool(ctx, "job_save", {"company": "乙", "title": "Agent 实习",
                                                 "url": "https://example.com/job/2", "jd": "负责 Agent"}, s.main)
    await s.agent.execute_tool(ctx, "job_update", {"ids": [1], "status": "interested", "notes": "想投"}, s.main)
    out = await s.agent.execute_tool(ctx, "job_detail", {"id": 1}, s.main)
    assert out.startswith("<untrusted ")  # the JD came from a web page
    assert "#1 某科技 · AI 应用开发实习 · 广州 [interested]" in out and "notes: 想投" in out
    assert "JD (as saved):" in out and "熟悉 LangGraph 或同类框架" in out and "history:" in out
    short = await s.agent.execute_tool(ctx, "job_detail", {"id": 2}, s.main)
    assert "the saved JD is short: open the link with browser_read" in short
    assert "ERROR: no job #9" in await s.agent.execute_tool(ctx, "job_detail", {"id": 9}, s.main)
    assert "id must be a job id" in await s.agent.execute_tool(ctx, "job_detail", {"id": "1"}, s.main)
