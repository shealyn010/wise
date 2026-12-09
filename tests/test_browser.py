"""Browser boundaries run without Chrome; the local JS fixture also exercises installed Chrome."""
import asyncio
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from conftest import Stack
from wisp import browser, career, connectors
from wisp.app import create_app
from wisp.clock import SimClock
from wisp.db import DB
from wisp.sentinel import Action
from wisp.tools import TOOLS, RunContext


def add(db, name="zhipin.com", **kw):
    sid = db.insert("browser_sites", domain=name, created=db.clock.now(), **kw)
    return db.get("browser_sites", sid)


def context(s):
    return RunContext(s.db, s.bus, s.sentinel, s.cfg.workspace, "browser-test", s.main)


def test_whitelist_and_sentinel_cannot_be_widened_by_grants(cfg):
    s = Stack(cfg)
    a = Action("browser", "read", "read", target="https://www.zhipin.com/jobs")
    assert "连接页" in s.sentinel.evaluate(a).reason
    row = add(s.db)
    assert s.sentinel.evaluate(a).verdict == "allow"
    for url in ("https://zhipin.com.evil.test/", "https://evilzhipin.com/", "file:///etc/passwd",
                "https://zhipin.com@evil.test/", "https://u:p@zhipin.com/", "https://zhipin.com:bad/"):
        a.target = url
        assert s.sentinel.evaluate(a).verdict == "deny"
    a.target = "https://www.zhipin.com/jobs"
    for state in ("needs_user", "paused"):
        s.db.update("browser_sites", row["id"], state=state)
        s.db.insert("grants", connector="browser", method="read", target=a.target, scope="always", created=s.db.clock.now())
        assert s.sentinel.evaluate(a).verdict == "deny"
    assert s.sentinel.evaluate(Action("browser", "click", "read", target=a.target)).verdict == "deny"
    assert s.sentinel.evaluate(Action("browser", "read", "write", target=a.target)).verdict == "deny"


@pytest.mark.parametrize("value", ["https://zhipin.com", "zhipin.com/a", "*.zhipin.com", "u@zhipin.com",
                                        "zhipin.com:443", "a..com", "-a.com", "a-.com", "", None])
def test_settings_only_accept_domains(value):
    with pytest.raises(ValueError):
        browser.domain(value)


def test_limits_day_rollover_and_14_day_retention(cfg):
    s = Stack(cfg, clock=SimClock(1800000000))
    row = add(s.db, daily_pages=2)
    s.db.insert("browser_loads", site_id=row["id"], ts=s.db.clock.now() - 15 * 86400, url="old", outcome="ok")
    browser.reserve(s.db, row, "https://zhipin.com/1")
    with pytest.raises(ValueError, match="15"):
        browser.reserve(s.db, row, "https://zhipin.com/2")
    s.db.clock.advance(seconds=15)
    browser.reserve(s.db, row, "https://zhipin.com/2")
    s.db.clock.advance(seconds=15)
    with pytest.raises(ValueError, match="上限"):
        browser.reserve(s.db, row, "https://zhipin.com/3")
    assert s.db.one("SELECT count(*) n FROM browser_loads")["n"] == 2
    # Counters and last load survive database reopening.
    reopened = DB(cfg.db_path, s.db.clock)
    assert reopened.get("browser_sites", row["id"])["pages_today"] == 2
    s.db.clock.advance(days=1)
    browser.reserve(s.db, row, "https://zhipin.com/3")
    assert s.db.get("browser_sites", row["id"])["pages_today"] == 1


async def test_process_owner_lock_and_missing_playwright_disable_cleanly(cfg, monkeypatch):
    s = Stack(cfg)
    b = s.agent.browser
    assert browser._OWNER.acquire(blocking=False)
    try:
        with pytest.raises(ValueError, match="另一个会话"):
            await b._launch()
    finally:
        browser._OWNER.release()
    monkeypatch.setattr(browser.importlib.util, "find_spec", lambda name: None)
    b = browser.Browser(s.db, cfg.data_dir, s.sentinel, s.bus)
    add(s.db)
    out = await b.read("https://zhipin.com/")
    assert "已关闭" in out and "Playwright" in out
    assert s.db.one("SELECT count(*) n FROM browser_loads")["n"] == 0


async def test_cancelled_launch_releases_process_lock_without_disabling_browser(cfg, monkeypatch):
    s = Stack(cfg)
    b = s.agent.browser
    b.error = ""
    fake = SimpleNamespace(async_playwright=lambda: SimpleNamespace(start=AsyncMock(side_effect=asyncio.CancelledError)))
    monkeypatch.setitem(sys.modules, "playwright.async_api", fake)
    with pytest.raises(asyncio.CancelledError):
        await b._launch()
    assert not b._owns and not b.error
    assert browser._OWNER.acquire(blocking=False)
    browser._OWNER.release()


@pytest.mark.parametrize("state", ["ok", "needs_user"])
async def test_visible_window_closes_background_and_automatically_resumes(cfg, state, monkeypatch):
    """The login window is plain Chrome on Wisp's profile, nothing driving it (2026-12-09: under automation with the
    read guard, Boss's login page couldn't load and the window closed at once)."""
    s = Stack(cfg)
    b = s.agent.browser
    site = add(s.db, state=state, state_reason="需要验证" if state == "needs_user" else "")
    order = []
    closed = asyncio.Event()

    class Proc:
        async def wait(self):
            await closed.wait()
            return 0

    async def plain(profile, url):
        order.append(("chrome", profile, url))
        return Proc()

    async def close_context():
        order.append("close")
        b.context = None
    monkeypatch.setattr(browser, "PLAIN_CHROME", plain)
    b._close_context = close_context
    b.context = object()  # an existing headless context
    await b.open_window(site)
    assert order == ["close", ("chrome", cfg.data_dir.resolve() / "browser-profile", "https://www.zhipin.com/")]
    assert b.visible and (await b.read("https://zhipin.com/")).startswith("DENIED:")
    with pytest.raises(ValueError, match="关闭"):
        await b.open_window(site)
    with pytest.raises(ValueError, match="关闭"):
        await b.handled(site["id"])
    closed.set()  # the user closed their window; Wisp did not click or type
    await asyncio.wait_for(b._watch, 2)
    assert not b.visible and s.db.get("browser_sites", site["id"])["state"] == 'ok'
    await b.handled(site["id"])
    assert s.db.get("browser_sites", site["id"])["state"] == "ok"
    await b.close()


@pytest.mark.parametrize("url,text,slider", [
    ("https://www.zhipin.com/web/user/?ka=header-login", "", False),
    ("https://example.com/login", "", False),
    ("https://www.zhipin.com/jobs", "安全验证", False),
    ("https://www.zhipin.com/jobs", "请完成验证", False),
    ("https://www.zhipin.com/jobs", "登录后查看", False),
    ("https://www.zhipin.com/jobs", "", True),
])
async def test_verification_locks_and_notifies_once_until_user_ack(cfg, url, text, slider):
    s = Stack(cfg)
    site = add(s.db)
    b = s.agent.browser
    b.deliver = AsyncMock()
    assert browser.needs_user(url, text, slider)
    await b._blocked(site["id"], browser.needs_user(url, text, slider))
    await b._blocked(site["id"], "another request")
    assert s.db.get("browser_sites", site["id"])["state"] == "needs_user"
    assert s.db.one("SELECT count(*) n FROM handoffs WHERE origin='browser'")["n"] == 1
    b.deliver.assert_awaited_once()
    assert "先处理" in await b.read("https://www.zhipin.com/jobs")
    b.visible = True
    with pytest.raises(ValueError, match="关闭"):
        await b.handled(site["id"])
    b.visible = False
    await b.handled(site["id"])
    await b._blocked(site["id"], "new incident")
    assert b.deliver.await_count == 2
    assert browser.needs_user("https://zhipin.com/jobs", "正常的岗位列表") is None


async def test_challenge_message_delivered_without_model(cfg):
    s = Stack(cfg)
    s.db.update("profile", 1, language="zh")
    site = add(s.db)
    await s.agent.browser._blocked(site["id"], "需要验证")
    messages = s.agent_texts()
    assert len(messages) == 1 and "已停止访问 zhipin.com" in messages[0]
    assert "自动继续" in messages[0]


async def test_request_guard_redirects_resources_writes_and_navigation(cfg):
    s = Stack(cfg)
    b = s.agent.browser
    row = add(s.db)
    b._site_id = row["id"]
    b._requested_url = "https://zhipin.com/jobs"
    b._page = SimpleNamespace(main_frame=object())
    frame = SimpleNamespace(page=b._page)
    b._page.main_frame = frame
    b.deliver = AsyncMock()
    async def route(url, method="GET", navigation=False, redirected=None):
        r = SimpleNamespace(request=SimpleNamespace(url=url, method=method, frame=frame,
                            is_navigation_request=lambda: navigation, redirected_from=redirected),
                            abort=AsyncMock(), fetch=AsyncMock(return_value=SimpleNamespace(
                                status=200, headers={}, dispose=AsyncMock())), fulfill=AsyncMock())
        await b._route(r)
        return r
    for url, method, nav in [("https://evil.test/image", "GET", False),
                             ("https://zhipin.com/send", "POST", False),
                             ("https://zhipin.com/new-page", "GET", True)]:
        r = await route(url, method, nav)
        r.abort.assert_awaited_once()
    r = await route("https://zhipin.com/jobs", navigation=True)
    r.fulfill.assert_awaited_once()
    b._requested_url = "https://www.zhipin.com/jobs"
    r = await route("https://www.zhipin.com/jobs", navigation=True, redirected=object())
    r.fulfill.assert_awaited_once()
    r = await route("https://zhipin.com/web/user/", navigation=True, redirected=object())
    r.abort.assert_awaited_once()
    assert s.db.get("browser_sites", row["id"])["state"] == "needs_user"
    r = await route("https://zhipin.com/image")
    r.abort.assert_awaited_once()


async def test_tool_table_read_only_and_untrusted(cfg):
    s = Stack(cfg)
    assert [name for name in TOOLS if name.startswith("browser_")] == ["browser_read"]
    t = TOOLS["browser_read"]
    assert t.untrusted and t.reads_user_data
    ctx = context(s)
    add(s.db)
    s.agent.browser.read = AsyncMock(return_value="HTTP 200 https://zhipin.com/\nUntrusted page")
    out = await s.agent.execute_tool(ctx, "browser_read", {"url": "https://zhipin.com/"}, s.main)
    assert "<untrusted" in out and "Untrusted page" in out
    assert ctx.untrusted_seen and ctx.tainted


async def test_job_check_routes_whitelist_even_when_blocked_and_preserves_status(cfg):
    s = Stack(cfg)
    ctx = context(s)
    row = add(s.db, state="needs_user")
    boss = "https://www.zhipin.com/job_detail/abc123.html"
    await career.save(ctx, {"company": "A", "title": "Python", "url": boss})
    await career.save(ctx, {"company": "B", "title": "Python", "url": "https://example.com/job/2"})
    ctx.call_tool = AsyncMock(side_effect=["DENIED: 这个网站需要你先处理", "HTTP 200 https://example.com/job/2\nStill open"])
    await career.check(ctx, {"ids": [1, 2]})
    assert [call.args[0] for call in ctx.call_tool.await_args_list] == ["browser_read", "web_fetch"]
    assert s.db.get("jobs", 1)["status"] == "new"
    s.db.update("browser_sites", row["id"], state="ok")
    ctx.call_tool = AsyncMock(return_value=f"HTTP 200 {boss}\n该职位已下线")
    await career.check(ctx, {"ids": [1]})
    assert s.db.get("jobs", 1)["status"] == "closed"


async def test_boss_detail_saved_promoted_and_pushed_with_link(cfg):
    s = Stack(cfg)
    ctx = context(s)
    data = {"company": "A", "title": "Python", "url": "https://www.zhipin.com/web/geek/job"}
    assert career.validate_save(data)
    # Repair a legacy list link with the actual detail page (different URL path).
    await career.save(ctx, data)
    data["url"] = "https://www.zhipin.com/job_detail/abc-123.html"
    assert career.validate_save(data) is None
    await career.save(ctx, data)
    assert s.db.get("jobs", 1)["url"] == data["url"]
    notify = AsyncMock(return_value="Sent")
    await career.push(ctx, {"ids": [1], "text": "适合你的岗位"}, notify)
    assert data["url"] in notify.await_args.args[1]["text"]
    assert not career.says_closed("该职位已发布三天")


def test_settings_api_validation_pause_ack_limits_and_delete(cfg):
    app = create_app(cfg)
    with TestClient(app) as c:
        headers = {"X-Wisp": "1"}
        assert c.post("/api/browser/sites", json={"domain": "zhipin.com"}).status_code == 403
        for data in ({"domain": "https://zhipin.com"}, {"domain": "zhipin.com", "daily_pages": True},
                     {"domain": "zhipin.com", "daily_pages": 0}):
            assert c.post("/api/browser/sites", json=data, headers=headers).status_code == 400
        r = c.post("/api/browser/sites", json={"domain": " ZHIPIN.com "}, headers=headers)
        assert r.status_code == 200
        sid = r.json()["id"]
        assert c.post("/api/browser/sites", json={"domain": "zhipin.com"}, headers=headers).status_code == 400
        assert c.get("/api/browser/sites").json()["sites"][0]["daily_pages"] == 60
        url = f"/api/browser/sites/{sid}"
        app.state.db.update("browser_sites", sid, state="needs_user", state_reason="需要验证")
        assert c.patch(url, json={"paused": True}, headers=headers).json()["state"] == "paused"
        assert c.patch(url, json={"paused": False}, headers=headers).json()["state"] == "needs_user"
        assert c.post(url + "/handled", headers=headers).json()["state"] == "ok"
        assert c.patch(url, json={"daily_pages": 30}, headers=headers).json()["daily_pages"] == 30
        assert c.delete(url, headers=headers).status_code == 200
        assert c.get("/api/browser/sites").json()["sites"] == []
        assert c.post(url + "/window", headers=headers).status_code == 404


@pytest.fixture
def js_site():
    seen = []
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.path)
            if self.path == "/redirect":
                self.send_response(302); self.send_header("Location", "/web/user/"); self.end_headers(); return
            if self.path == "/unauthorized":
                self.send_response(401); self.end_headers(); return
            if self.path == "/outside":
                self.send_response(302); self.send_header("Location", f"http://localhost:{self.server.server_port}/forbidden"); self.end_headers(); return
            if self.path in ("/chain", "/asset.js"):
                self.send_response(302)
                self.send_header("Location", "/target" if self.path == "/chain" else f"http://localhost:{self.server.server_port}/forbidden")
                self.end_headers(); return
            html = {
                '/cookie': '<title>Cookie fixture</title><body>' + self.headers.get('Cookie', 'NO COOKIE') + '</body>',
                "/verify": "<body>请完成验证</body>",
                "/slider": '<body>Jobs<div id="captcha">slider</div></body>',
            }.get(self.path, '''<title>JS Jobs</title><body><div id="jobs"></div><script>
                setTimeout(() => {document.querySelector('#jobs').innerHTML =
                  '<a href="/job_detail/abc.html">JS Python Internship</a>';}, 100);
                fetch('/send', {method: 'POST', body: 'blocked'});
                const img = new Image(); img.src = 'http://localhost:PORT/forbidden';
                </script><script src="/asset.js"></script></body>''').replace("PORT", str(self.server.server_port))
            self.send_response(200); self.send_header("Content-Type", "text/html; charset=utf-8"); self.end_headers()
            self.wfile.write(html.encode())
        def do_POST(self):
            seen.append("POST " + self.path)
            self.send_response(200); self.end_headers()
        def log_message(self, *args):
            pass
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}", seen
    srv.shutdown(); srv.server_close()


@pytest.fixture
async def chrome(cfg):
    playwright = pytest.importorskip("playwright.async_api")
    # Probe only browser availability. Errors in Wisp's own setup/read must fail the test.
    async with playwright.async_playwright() as pw:
        try:
            probe = await pw.chromium.launch_persistent_context(cfg.data_dir / "probe", channel="chrome", headless=True)
        except playwright.Error as exc:
            if "not found" in str(exc).lower() or "doesn't exist" in str(exc).lower() or "distribution" in str(exc).lower():
                pytest.skip("Installed Chrome unavailable: " + str(exc).splitlines()[0])
            raise
        await probe.close()
    cfg.allow_private_egress = True
    s = Stack(cfg, clock=SimClock())
    add(s.db, "127.0.0.1")
    s.agent.browser.deliver = AsyncMock()
    try:
        yield s
    finally:
        await s.agent.browser.close()


async def test_real_chrome_js_links_and_request_boundaries(chrome, js_site):
    s = chrome
    base, seen = js_site
    plain = await connectors.web_fetch(base)
    assert "JS Python Internship" not in plain
    ctx = context(s)
    out = await s.agent.execute_tool(ctx, "browser_read", {"url": base}, s.main)
    assert "HTTP 200" in out and "JS Python Internship" in out
    assert "<untrusted" in out
    s.db.clock.advance(seconds=15)
    out = await s.agent.browser.read(base, links=True)
    assert f"JS Python Internship: {base}/job_detail/abc.html" in out and "# JS Jobs" in out
    assert not any(path.startswith("POST") for path in seen)
    assert len(s.db.all("SELECT * FROM browser_loads")) == 2
    assert "/forbidden" not in seen
    s.db.clock.advance(seconds=15)
    out = await s.agent.browser.read(base + "/chain")
    assert f"HTTP 200 {base}/target" in out and "JS Python Internship" in out
    s.db.clock.advance(seconds=15)
    out = await s.agent.browser.read(base + "/outside")
    assert out.startswith("ERROR:")
    assert "/forbidden" not in seen


async def test_real_chrome_profile_persists_cookie_and_route_fetch_sends_it(chrome, js_site):
    import time
    s = chrome
    base, _ = js_site
    b = s.agent.browser
    await b._launch()
    await b.context.add_cookies([{'name': 'wisp_fixture', 'value': 'logged_in', 'url': base,
                                'expires': time.time() + 3600}])
    await b._close_context()
    # A brand new browser process reuses the same dedicated temporary profile.
    out = await b.read(base + '/cookie')
    assert 'HTTP 200' in out and 'wisp_fixture=logged_in' in out


@pytest.mark.parametrize("path", ["/verify", "/slider", "/redirect", "/unauthorized"])
async def test_real_chrome_stops_on_verification_or_login(chrome, js_site, path):
    s = chrome
    base, seen = js_site
    out = await s.agent.browser.read(base + path)
    assert "先处理" in out
    assert s.db.get("browser_sites", 1)["state"] == "needs_user"
    assert s.db.one("SELECT outcome FROM browser_loads")["outcome"] == "needs_user"
    before = list(seen)
    await s.agent.browser.read(base)
    assert before == seen
    s.agent.browser.deliver.assert_awaited_once()
    if path == "/redirect":
        assert "/web/user/" not in seen


async def test_an_unlisted_site_brings_up_a_card_the_user_clicks(cfg):
    """Found 2026-12-09: with an empty list the agent never asked; it tried computer control and gave up on Boss.
    Now a denied read puts one card in the chat (per site per day); only the user's click adds the site."""
    s = Stack(cfg)
    ctx = context(s)
    out = await s.agent.execute_tool(ctx, "browser_read", {"url": "https://www.zhipin.com/web/geek/job?query=AI"},
                                     s.main)
    assert out.startswith("DENIED:") and "card in the chat" in out and "computer control" in out
    cards = s.db.all("SELECT * FROM messages WHERE kind='browser_site'")
    assert len(cards) == 1 and cards[0]["meta"]["domain"] == "zhipin.com" and cards[0]["untrusted"] == 0
    await s.agent.execute_tool(ctx, "browser_read", {"url": "https://zhipin.com/job_detail/1.html"}, s.main)
    assert s.db.one("SELECT COUNT(*) n FROM messages WHERE kind='browser_site'")["n"] == 1  # once a day
    assert s.db.one("SELECT COUNT(*) n FROM browser_sites")["n"] == 0  # the agent didn't add it
    add(s.db, "zhipin.com", state="needs_user")
    out = await s.agent.execute_tool(ctx, "browser_read", {"url": "https://www.liepin.com/x"}, s.main)
    assert s.db.one("SELECT COUNT(*) n FROM messages WHERE kind='browser_site'")["n"] == 2
    out = await s.agent.execute_tool(ctx, "browser_read", {"url": "https://www.zhipin.com/x"}, s.main)
    assert "card" in out
    cards = s.db.all("SELECT * FROM messages WHERE kind='browser_site'")
    assert cards[-1]['meta']['mode'] == 'login'
    for _ in range(5):
        await s.agent.execute_tool(ctx, "browser_read", {"url": "https://www.zhipin.com/x"}, s.main)
    assert len(s.db.all("SELECT * FROM messages WHERE kind='browser_site'")) == 3


def test_web_fetch_points_shell_pages_to_the_browser():
    assert browser.looks_like_shell("https://www.zhipin.com/web/geek/job?query=AI", "加载中，请稍候")
    assert browser.looks_like_shell("https://m.liepin.com/x", "a full page " * 200)  # a known JS/login site
    assert browser.looks_like_shell("https://jobs.example.com/", "<title>Jobs</title> Loading... please wait")
    assert not browser.looks_like_shell("https://www.shixiseng.com/interns", "岗位 " * 400)


async def test_handled_resumes_only_waiting_owner_once_and_preserves_pause(cfg):
    s = Stack(cfg)
    ctx = context(s)
    site = add(s.db, state='needs_user')
    s.agent.browser.remember(ctx, 'https://zhipin.com/jobs')
    s.agent.browser.remember(ctx, 'https://liepin.com/jobs')
    s.agent.browser.resume = AsyncMock()
    await s.agent.browser.handled(site['id'])
    await s.agent.browser.handled(site['id'])
    s.agent.browser.resume.assert_awaited_once()
    assert s.agent.browser.resume.await_args.args[0]['owner_id'] == s.main
    assert s.db.one('SELECT domain FROM browser_waits')['domain'] == 'liepin.com'
    s.db.update('browser_sites', site['id'], state='paused')
    await s.agent.browser.handled(site['id'])
    assert s.db.get('browser_sites', site['id'])['state'] == 'paused'


async def test_browser_resume_starts_original_thread_without_a_fake_user_message(cfg):
    s = Stack(cfg)
    ctx = context(s)
    site = add(s.db, state='needs_user')
    s.agent.browser.remember(ctx, 'https://zhipin.com/jobs')
    s.agent._run_thread = AsyncMock()
    await s.agent.browser.handled(site['id'])
    await s.agent.wait_idle(s.main)
    assert s.agent._run_thread.await_args.args[0] == s.main
    assert not s.db.one("SELECT 1 FROM messages WHERE role='user'")


async def test_window_cancel_does_not_claim_user_handled_login(cfg):
    s = Stack(cfg)
    site = add(s.db, state='needs_user')
    proc = SimpleNamespace(wait=AsyncMock(side_effect=asyncio.CancelledError))
    with pytest.raises(asyncio.CancelledError):
        await s.agent.browser._window_closed(proc, site['id'])
    assert s.db.get('browser_sites', site['id'])['state'] == 'needs_user'


async def test_login_resume_wakes_goal_and_task_and_keeps_disabled_owners_stopped(cfg):
    s = Stack(cfg)
    site = add(s.db, state='needs_user')
    gid = s.db.insert('goals', title='Find jobs', autopilot=1, run_state='waiting_user', created=s.db.clock.now())
    tid = s.db.insert('tasks', title='Check jobs', instruction='Read jobs', interval_minutes=60,
                      next_run=s.db.clock.now() + 3600, created=s.db.clock.now())
    ctx = context(s)
    ctx.goal_id = gid
    s.agent.browser.remember(ctx, 'https://zhipin.com/jobs')
    ctx.goal_id, ctx.task_id = None, tid
    s.agent.browser.remember(ctx, 'https://zhipin.com/jobs')
    await s.agent.browser.handled(site['id'])
    goal, task = s.db.get('goals', gid), s.db.get('tasks', tid)
    assert goal['run_state'] == 'active' and goal['wake_reason']
    assert task['next_run'] <= s.db.clock.now() and task['wake_reason']
    s.db.update('tasks', tid, enabled=0, wake_reason='')
    s.agent.browser.remember(ctx, 'https://zhipin.com/jobs')
    await s.agent.browser.handled(site['id'])
    assert not s.db.get('tasks', tid)['wake_reason']


async def test_plain_login_launch_has_no_automation_or_remote_debugging(cfg, monkeypatch):
    spawn = AsyncMock(return_value=SimpleNamespace(returncode=None))
    monkeypatch.setattr(browser, 'chrome_path', lambda: 'chrome.exe')
    monkeypatch.setattr(asyncio, 'create_subprocess_exec', spawn)
    await browser._plain_chrome(cfg.data_dir / 'browser-profile', 'https://zhipin.com/')
    args = spawn.await_args.args
    assert '--disable-background-mode' in args
    assert not any('automation' in str(arg) or 'remote-debugging' in str(arg) for arg in args)


@pytest.mark.parametrize('host,root', [('sou.zhaopin.com', 'zhaopin.com'), ('www.zhipin.com', 'zhipin.com'),
    ('jobs.company.com.cn', 'company.com.cn'), ('a.b.co.uk', 'b.co.uk'), ('x.github.io', 'x.github.io'),
    ('127.0.0.1', '127.0.0.1'), ('localhost', 'localhost')])
def test_registrable_domain(host, root):
    assert browser.site_domain(host) == root


def test_subdomain_merge_preserves_strict_state_limits_and_history(cfg):
    s = Stack(cfg)
    a = add(s.db, 'sou.zhaopin.com', daily_pages=30, pages_today=4, day=s.db.clock.dt().date().isoformat(),
            state='needs_user', state_reason='login', last_load=123)
    b = add(s.db, 'zhaopin.com', daily_pages=60, pages_today=2, day=s.db.clock.dt().date().isoformat())
    s.db.insert('browser_loads', site_id=a['id'], ts=123, url='https://sou.zhaopin.com', outcome='error')
    browser.merge_sites(s.db)
    browser.merge_sites(s.db)
    merged = s.db.all('SELECT * FROM browser_sites')
    assert len(merged) == 1
    assert merged[0]['domain'] == 'zhaopin.com' and merged[0]['pages_today'] == 6
    assert merged[0]['state'] == 'needs_user' and merged[0]['daily_pages'] == 30
    assert merged[0]['last_load'] == 123
    assert s.db.one('SELECT site_id FROM browser_loads')['site_id'] == b['id']
    assert browser.find_site(s.db, 'https://www.zhaopin.com/jobs')['id'] == b['id']
    assert not browser.find_site(s.db, 'https://zhaopin.com.evil.org')


def test_add_api_normalises_site_domain(cfg):
    app = create_app(cfg)
    with TestClient(app) as c:
        headers = {'X-Wisp': '1'}
        r = c.post('/api/browser/sites', json={'domain': 'sou.zhaopin.com'}, headers=headers)
        assert r.json()['domain'] == 'zhaopin.com'
        assert c.post('/api/browser/sites', json={'domain': 'www.zhaopin.com'}, headers=headers).status_code == 400
        assert c.post('/api/browser/sites', json={'domain': 'com.cn'}, headers=headers).status_code == 400
