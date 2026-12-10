"""User-authorised, read-only Chrome. No agent-facing interaction or account management API.

Playwright guards every network request, including redirects and resources. The paired extension
opens only user-added HTTPS sites, checks the target before reading, and uses native host permissions.
Only the user may log in, in their own tab or a visible session using Wisp's dedicated profile.
"""
from __future__ import annotations

import asyncio
import importlib.util
import re
import threading
import ipaddress
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit

from . import connectors, handoff
from .clip import clip
from .lang import say
import tldextract

# Bundled Public Suffix List only: domain normalisation must never fetch a list over the network.
_SUFFIX = tldextract.TLDExtract(suffix_list_urls=(), cache_dir=None, include_psl_private_domains=True)

INTERVAL = 15
RETENTION = 14 * 86400
_OWNER = threading.Lock()  # one persistent context in this process, including visible login
VERIFY_PHRASES = ("安全验证", "请完成验证", "登录后查看", "请先登录", "扫码登录后", "拖动滑块",
                  "访问异常", "人机验证", "验证连接安全性", "security verification", "verify you are human",
                  "protected by tencent cloud edgeone")
SLIDERS = '.nc-container, .nc_wrapper, [class*="geetest"], [id*="captcha"], [class*="captcha"], [class*="slider-verify"]'


def _url(value):
    parsed = urlsplit(value)
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path or "/", parsed.query, ""))


def domain(value: str) -> str:
    """Settings accept a domain only, never a URL, port, credentials or wildcard."""
    if not isinstance(value, str):
        raise ValueError("请只填写网站域名，例如 zhipin.com")
    value = value.strip().lower().rstrip(".")
    try:
        value = value.encode("idna").decode("ascii")
    except UnicodeError:
        raise ValueError("请只填写网站域名，例如 zhipin.com") from None
    if len(value) > 253 or not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", value) or any(
            not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", p) for p in value.split(".")):
        raise ValueError("请只填写网站域名，例如 zhipin.com")
    return value


def site_domain(value: str) -> str:
    host = domain(value)
    try:
        ipaddress.ip_address(host)
        return host
    except ValueError:
        pass
    parts = _SUFFIX(host)
    if parts.suffix and not parts.domain:
        raise ValueError('请填写网站主域名，不能添加公共后缀')
    return parts.top_domain_under_public_suffix or host


def merge_sites(db):
    """Upgrade user-added subdomains, retaining the strictest state/limit and all load history."""
    db.execute('SAVEPOINT browser_domains')
    try:
        _merge_sites(db)
        db.execute('RELEASE browser_domains')
    except BaseException:
        db.execute('ROLLBACK TO browser_domains')
        db.execute('RELEASE browser_domains')
        raise


def _merge_sites(db):
    groups = {}
    for row in db.all('SELECT * FROM browser_sites ORDER BY id'):
        groups.setdefault(site_domain(row['domain']), []).append(row)
    day = db.clock.dt().date().isoformat()
    for root, rows in groups.items():
        if len(rows) == 1 and rows[0]['domain'] == root:
            continue
        keep = next((r for r in rows if r['domain'] == root), rows[0])
        state = max(rows, key=lambda r: {'ok': 0, 'needs_user': 1, 'paused': 2}[r['state']])['state']
        reason = next((r['state_reason'] for r in rows if r['state_reason']), '')
        for row in rows:
            if row['id'] != keep['id']:
                db.execute('UPDATE browser_loads SET site_id=? WHERE site_id=?', (keep['id'], row['id']))
                db.execute("UPDATE handoffs SET origin_id=? WHERE origin='browser' AND origin_id=?",
                           (keep['id'], row['id']))
                db.execute('DELETE FROM browser_sites WHERE id=?', (row['id'],))
        db.update('browser_sites', keep['id'], domain=root, state=state, state_reason=reason,
                  daily_pages=min(r['daily_pages'] for r in rows), day=day,
                  pages_today=sum(r['pages_today'] for r in rows if r['day'] == day),
                  last_load=max((r['last_load'] for r in rows if r['last_load'] is not None), default=None),
                  created=min(r['created'] for r in rows))


def find_site(db, url: str) -> dict | None:
    try:
        parsed = urlsplit(url)
        parsed.port
        if parsed.scheme not in ("http", "https") or parsed.username or parsed.password:
            return None
        host = domain(parsed.hostname or "")
    except ValueError:
        return None
    return next((s for s in db.all("SELECT * FROM browser_sites ORDER BY length(domain) DESC")
                 if host == s["domain"] or host.endswith("." + s["domain"])), None)


def denial(db, url: str) -> str | None:
    site = find_site(db, url)
    if not site:
        return "只能看你在连接页加过的网站"
    if site["state"] == "needs_user":
        return "这个网站需要你先处理，请打开登录窗口；自行处理后关闭所有 Wisp 专用 Chrome 窗口，我会自动继续"
    if site["state"] != "ok":
        return "这个网站已暂停，请在连接页恢复"
    return None


# Sites that send Playwright's headless Chrome to verification pages (EdgeOne / geetest, tested 2026-12-09): with the
# extension paired they are read only through the user's Edge.
BLOCKS_HEADLESS = ("zhipin.com", "zhaopin.com")
RETRY_STOPPED = 300

# Sites whose pages are empty shells without JavaScript or a login: web_fetch can't read them.
NEEDS_BROWSER = ("zhipin.com", "zhaopin.com", "liepin.com", "lagou.com", "maimai.cn", "linkedin.com",
                 "51job.com", "nowcoder.com", "kanzhun.com")
SHELL_PHRASES = ("加载中", "请稍候", "loading...", "please enable javascript", "需要启用 javascript",
                 "you need to enable javascript")


def looks_like_shell(url: str, text: str) -> bool:
    """A page web_fetch got that has nothing to read without a browser: a known JS/login site, or a tiny body that
    only says it is loading."""
    try:
        host = site_domain(urlsplit(url).hostname or "")
    except ValueError:
        return False
    if any(host == d or host.endswith("." + d) for d in NEEDS_BROWSER):
        return True
    body = re.sub(r"\s+", " ", text or "").strip().lower()
    return len(body) < 600 and any(p in body for p in SHELL_PHRASES)


def suggest_site(agent, thread_id: int | None, url: str) -> str:
    """When the agent wants a site the user hasn't added: one card in the chat (per site per day) with a button
    that adds it and opens the login window. Only the user's click adds it. Returns what to tell the model."""
    try:
        host = site_domain(urlsplit(url).hostname or "")
    except ValueError:
        return ""
    host = host[4:] if host.startswith("www.") else host  # adding the site covers its www. and other subdomains
    db = agent.db
    site = find_site(db, url)
    if site and site['state'] != 'needs_user':
        return ""
    mode = 'login' if site else 'add'
    thread_id = thread_id or (db.one("SELECT id FROM threads WHERE kind='main'") or {}).get("id")
    if not host or not thread_id:
        return ""
    recent = db.all("SELECT meta,created FROM messages WHERE kind='browser_site' AND thread_id=? AND created>?",
                    (thread_id, db.clock.now() - 86400))
    matching = [m for m in recent if (m['meta'] or {}).get('domain') == host
                and (m['meta'] or {}).get('mode', 'add') == mode]
    if len(matching) < (3 if site else 1):
        # Repeated denied reads don't flood the chat; a later retry still gets an accessible entry.
        if matching and max(m['created'] for m in matching) > db.clock.now() - 300:
            return " The login card is already in this chat; don't ask for screenshots."
        agent.post_message(thread_id, "agent", "browser_site",
                           (f"{host} 需要你重新登录。" if site else f"{host} 需要登录或浏览器才能看。")
                           + ("请在你的浏览器里授权，并自行登录或验证。完成后关闭登录标签页，"
                              if agent.browser.extension.status()['online'] else
                              "请在窗口里自行登录或验证。完成后关闭这个 Wisp 专用 Chrome 的所有窗口，")
                           + "我会自动继续；不会处理验证码，也不会联系 HR。",
                           {"domain": host, "mode": mode, "site_id": site['id'] if site else None}, untrusted=False)
    if site:
        return (' The login card is in this chat to reopen the existing site window; do not add the site again. '
                'Only after background failure, computer_browse can ask once for foreground fallback; '
                'never request screenshots before that consent.')
    return (f" I put a card in the chat asking the user to add {host} to the background browser and log in (only "
            "they can). Tell them in one line, carry on with other sources, and don't try computer control to open "
            "a browser.")


def needs_user(url: str, text: str, slider: bool = False) -> str | None:
    path = urlsplit(url).path.lower()
    if "/web/user/" in path or re.search(r"/(?:login|signin|passport)(?:[/.]|$)", path):
        return "需要登录"
    if re.search(r"/(?:captcha|challenge|security-check)(?:[/.]|$)", path):
        return "需要安全验证"
    if slider or any(p in text.lower() for p in VERIFY_PHRASES):
        return "需要登录或安全验证"
    return None


def today(db, site: dict) -> dict:
    day = db.clock.dt().date().isoformat()
    if site["day"] != day:
        db.update("browser_sites", site["id"], day=day, pages_today=0)
        site = {**site, "day": day, "pages_today": 0}
    return site


def reserve(db, site: dict, url: str) -> int:
    """Charge before opening; failed/verification loads also count. Called under the browser lock."""
    site = today(db, db.get("browser_sites", site["id"]))
    if site["pages_today"] >= site["daily_pages"]:
        raise ValueError("这个网站今天已达到读取页数上限")
    now = db.clock.now()
    if site["last_load"] is not None and now - site["last_load"] < INTERVAL:
        raise ValueError("同一网站两次打开页面至少间隔 15 秒，请稍后再试")
    db.update("browser_sites", site["id"], last_load=now, pages_today=site["pages_today"] + 1)
    db.execute("DELETE FROM browser_loads WHERE ts<?", (now - RETENTION,))
    return db.insert("browser_loads", site_id=site["id"], ts=now, url=url, outcome="loading")


def chrome_path() -> str | None:
    """The installed Chrome, for the user's own login window."""
    import os
    import shutil
    for base in (os.environ.get("PROGRAMFILES", r"C:\Program Files"), os.environ.get("PROGRAMFILES(X86)", ""),
                 os.environ.get("LOCALAPPDATA", "")):
        if base and Path(base, "Google", "Chrome", "Application", "chrome.exe").is_file():
            return str(Path(base, "Google", "Chrome", "Application", "chrome.exe"))
    return shutil.which("chrome") or shutil.which("google-chrome") or shutil.which("chromium")


async def _plain_chrome(profile: Path, url: str):
    """Start ordinary Chrome on Wisp's profile at url (no automation, no remote debugging). Returns the process; it
    ends when the user closes the window."""
    exe = chrome_path()
    if not exe:
        raise ValueError("找不到本机 Chrome，无法打开登录窗口")
    proc = await asyncio.create_subprocess_exec(exe, f"--user-data-dir={profile}", "--no-first-run",
                                                "--no-default-browser-check", "--disable-background-mode", "--new-window", url,
                                                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
                                                stderr=asyncio.subprocess.DEVNULL)
    await asyncio.sleep(.3)
    if proc.returncode is not None:
        raise ValueError('登录窗口未能持续打开，专用 profile 可能已被其他 Chrome 占用；请关闭后重试')
    return proc


PLAIN_CHROME = _plain_chrome  # tests swap this


class Browser:
    def __init__(self, db, data_dir: Path, sentinel, bus, deliver=None):
        self.db, self.sentinel, self.bus, self.deliver = db, sentinel, bus, deliver
        self.profile = Path(data_dir).resolve() / "browser-profile"
        self.lock = asyncio.Lock()
        self.context = self.playwright = None
        self.visible = False
        self.error = "" if importlib.util.find_spec("playwright") else "后台浏览器已关闭：请安装 Playwright 和本机 Chrome"
        self._owns = False
        self._page = None
        self._watch = None
        self._site_id = None
        self._redirects = {}
        self._navigating = set()
        self._redirect_tasks = set()
        self._route_error = ""
        self.resume = None
        from .browser_extension import ExtensionBridge
        from .edge import UserEdge
        self.extension = ExtensionBridge(self)
        self.user_edge = UserEdge(self.extension)
        self._asked = {}  # site id -> when its browser permission tab was last opened
        self._retried = {}  # site id -> when a stopped site was last retried through the extension
        if sentinel is not None:
            sentinel.browser_retry = self.may_retry
        merge_sites(db)

    def remember(self, ctx, url):
        kind = 'goal' if ctx.goal_id else 'task' if ctx.task_id else 'thread'
        owner = ctx.goal_id or ctx.task_id or ctx.thread_id
        if owner is None or ctx.source:
            return
        host = site_domain(urlsplit(url).hostname or '')
        self.db.execute('INSERT OR REPLACE INTO browser_waits(domain,owner_kind,owner_id,created,url) VALUES(?,?,?,?,?)',
                        (host.removeprefix('www.'), kind, owner, self.db.clock.now(), url))

    def forget(self, ctx, url):
        kind = 'goal' if ctx.goal_id else 'task' if ctx.task_id else 'thread'
        owner = ctx.goal_id or ctx.task_id or ctx.thread_id
        self.db.execute('DELETE FROM browser_waits WHERE domain=? AND owner_kind=? AND owner_id=?',
                        (site_domain(urlsplit(url).hostname or ''), kind, owner))

    async def _resume_site(self, site):
        for wait in self.db.all('SELECT * FROM browser_waits'):
            if find_site(self.db, wait['url']) == site:
                if self.resume and wait['created'] > self.db.clock.now() - 86400:
                    await self.resume(wait)
                self.db.execute('DELETE FROM browser_waits WHERE id=?', (wait['id'],))

    async def _close_context(self):
        context, self.context = self.context, None
        try:
            if context:
                await context.close()
        finally:
            try:
                if self.playwright:
                    await self.playwright.stop()
            finally:
                self.playwright = None
                if self._owns:
                    self._owns = False
                    _OWNER.release()

    async def close(self):
        for task in self._redirect_tasks:
            task.cancel()
        await asyncio.gather(*self._redirect_tasks, return_exceptions=True)
        if self._watch:
            self._watch.cancel()
            await asyncio.gather(self._watch, return_exceptions=True)
            self._watch = None
        async with self.lock:
            await self._close_context()
            self.visible = False

    async def _launch(self, visible=False):
        if self.error:
            raise ValueError(self.error)
        if not _OWNER.acquire(blocking=False):
            raise ValueError("后台浏览器正被另一个会话使用")
        self._owns = True
        try:
            from playwright.async_api import async_playwright
            self.playwright = await async_playwright().start()
            self.context = await self.playwright.chromium.launch_persistent_context(
                self.profile, channel="chrome", headless=not visible, service_workers="block",
                accept_downloads=False, timeout=15000)
            self.visible = visible
            await self.context.route("**/*", self._route)
            await self.context.route_web_socket("**/*", lambda ws: ws.close())
            # Close restored/default pages before any explicit navigation.
            for page in self.context.pages:
                await page.close()
        except BaseException as exc:
            await self._close_context()
            if isinstance(exc, asyncio.CancelledError):
                raise
            self.error = "后台浏览器已关闭：无法启动本机 Chrome，请确认 Chrome 和 Playwright 可用后重启 Wisp"
            raise ValueError(self.error) from None

    def may_retry(self, site) -> bool:
        """A site stopped for login / verification may be read again through the user's own Edge."""
        return bool(site and site['state'] == 'needs_user' and self.extension.available(site)
                    and self.db.clock.now() - self._retried.get(site['id'], 0) > RETRY_STOPPED)

    async def _blocked(self, site_id: int, reason: str):
        self._retried[site_id] = self.db.clock.now()  # no extension retry for RETRY_STOPPED after a fresh stop
        # Atomic state transition makes notification once per incident, even with several blocked requests.
        changed = self.db.execute("UPDATE browser_sites SET state='needs_user', state_reason=? "
                                  "WHERE id=? AND state='ok'", (reason, site_id)).rowcount
        if not changed:
            return
        site = self.db.get("browser_sites", site_id)
        extension = self.extension.status()['online']
        text = say(self.db,
                   f"Browser access to {site['domain']} has stopped. Handle login or verification yourself, then close "
                   "the login tab in your browser to resume. Wisp will not handle verification or contact HR."
                   if extension else
                   f"Browser access to {site['domain']} has stopped. Open its window on Connections to log in or "
                   "verify, then close all Wisp Chrome windows to resume automatically. Wisp will not handle verification or contact HR.",
                   f"后台浏览器已停止访问 {site['domain']}。请在你的浏览器标签页中自行登录或验证，完成后关闭该标签页，我会自动继续。Wisp 不处理验证，也不会联系 HR。"
                   if extension else
                   f"后台浏览器已停止访问 {site['domain']}。请打开窗口，自己登录或完成验证后关闭所有 Wisp 专用 Chrome 窗口，我会自动继续。Wisp 不处理验证，也不会联系 HR。")
        hid = handoff.submit(self.db, "browser", site_id, "后台浏览器需要你处理", text,
                             kind="awaited", untrusted=False, tainted=False)
        self.bus.publish("browser")
        if self.deliver:
            await self.deliver(hid)

    async def _route(self, route):
        request = route.request
        site = find_site(self.db, request.url)
        reason = self.sentinel.check_egress(request.url) if site else "not whitelisted"
        if reason or (not self.visible and (not site or site["state"] != "ok" or request.method not in ("GET", "HEAD"))):
            await route.abort()
            return
        if not self.visible and request.is_navigation_request():
            issue = needs_user(request.url, "")
            if issue:
                await route.abort()
                await self._blocked(self._site_id, issue)
                return
            # Only the requested document and its HTTP redirects. No JS navigation, popups or iframes.
            if request.frame.page != self._page or request.frame != self._page.main_frame:
                await route.abort()
                return
            if _url(request.url) != _url(self._requested_url):
                await route.abort()
                return
            if site["id"] != self._site_id:
                await route.abort()
                return
        # Playwright calls route handlers only for the FIRST hop of a redirect. Never continue/fulfill a 3xx:
        # fetch just this response, inspect Location, then open an authorised destination as a fresh request.
        response = None
        try:
            response = await route.fetch(max_redirects=0, max_retries=0, timeout=15000)
            if not self.visible and request.is_navigation_request() and response.status in (401, 403):
                await route.abort()
                await self._blocked(self._site_id, "登录失效或访问受限，请在窗口里检查")
                return
            if 300 <= response.status < 400 and response.headers.get("location"):
                target = urljoin(request.url, response.headers["location"])
                destination = find_site(self.db, target)
                reason = self.sentinel.check_egress(target) if destination else "跳转目标不在你添加的网站内"
                if not self.visible and destination:
                    reason = reason or denial(self.db, target)
                    if destination["id"] != self._site_id:
                        reason = reason or "跨网站跳转已停止，请单独读取目标网站"
                issue = needs_user(target, "") if not self.visible and request.is_navigation_request() else None
                if issue:
                    await self._blocked(self._site_id, issue)
                    reason = issue
                if reason:
                    await route.abort()
                    self._route_error = reason
                elif request.is_navigation_request():
                    page = request.frame.page
                    self._redirects[page] = target
                    # Commit an inert document instead of aborting: an abort starts Chrome's error-page
                    # navigation, which can race the next authorised goto.
                    await route.fulfill(status=200, content_type="text/html", body="<html><body></body></html>")
                    if self.visible and page not in self._navigating:
                        task = asyncio.create_task(self._follow_visible(page, target))
                        self._redirect_tasks.add(task)
                        task.add_done_callback(self._redirect_tasks.discard)
                else:
                    await route.abort()
                # Redirecting resources are blocked; no unexamined hop reaches the network.
                return
            await route.fulfill(response=response)
        except Exception:
            try:
                await route.abort()
            except Exception:
                pass  # the page may have closed on timeout
        finally:
            if response:
                await response.dispose()

    async def _navigate(self, page, url):
        self._navigating.add(page)
        try:
            for _ in range(10):
                self._redirects.pop(page, None)
                if not self.visible:
                    self._requested_url = url
                try:
                    response = await page.goto(url, wait_until="domcontentloaded", timeout=15000)
                except Exception:
                    target = self._redirects.pop(page, None)
                    if not target:
                        raise
                    url = target
                    continue
                target = self._redirects.pop(page, None)
                if not target:
                    return response
                url = target
            raise ValueError("页面跳转次数过多，已停止")
        finally:
            self._navigating.discard(page)
            self._redirects.pop(page, None)

    async def _follow_visible(self, page, url):
        try:
            await page.wait_for_load_state("domcontentloaded", timeout=15000)
            await self._navigate(page, url)
        except Exception:
            pass  # the user may close the window while navigating

    async def _inspect(self, page, site_id):
        text = await page.locator("body").inner_text(timeout=1500)
        slider = False
        for frame in page.frames:
            matches = frame.locator(SLIDERS)
            for i in range(min(await matches.count(), 20)):
                if await matches.nth(i).is_visible():
                    slider = True
                    break
            if needs_user(frame.url, ""):
                slider = True
        # EdgeOne's check page says "Security Verification" only in its title.
        issue = needs_user(page.url, text + " " + await page.title(), slider)
        if issue:
            await self._blocked(site_id, issue)
            raise ValueError("这个网站需要你先处理，已停止访问并通知你")
        if reason := denial(self.db, page.url):
            raise ValueError(reason)
        return text

    async def read(self, url: str, links=False) -> str:
        async with self.lock:
            retry = False
            if reason := denial(self.db, url):
                # A site stopped for login / verification is retried through the user's own Edge every 5 minutes:
                # the user handles it in the browser they use anyway, and may never come back to close a tab.
                # (Found 2026-12-09: a stale stop from the old Chrome path kept refusing reads that Edge could do.)
                stopped = find_site(self.db, url)
                if not (urlsplit(url).scheme == 'https' and self.may_retry(stopped)):
                    return "DENIED: " + reason
                self._retried[stopped['id']] = self.db.clock.now()
                retry = True
            if self.visible:
                return "DENIED: 登录 / 验证窗口尚未关闭。请自行处理后关闭所有 Wisp 专用 Chrome 窗口，我会自动继续"
            if reason := self.sentinel.check_egress(url):
                return "DENIED: " + reason
            site = find_site(self.db, url)
            load = page = None
            try:
                if urlsplit(url).scheme == 'https' and not self.extension.available(site):
                    if self.extension.status()['online']:
                        # The extension in the user's Edge is there but this site isn't granted yet: open its
                        # permission tab there (once per 10 minutes) instead of a page the site would block.
                        now = self.db.clock.now()
                        if now - self._asked.get(site['id'], 0) > 600:
                            self._asked[site['id']] = now
                            self.extension.enqueue('authorize', site)
                        return ('DENIED: 已在你的 Edge 里打开授权页：点「授权 ' + site['domain'] + '」并同意，'
                                '之后我就能在你的 Edge 后台读这个网站。')
                    await self.user_edge.ensure(site)  # opens the user's Edge if the paired extension is offline
                    if (not self.extension.available(site) and site['domain'] in BLOCKS_HEADLESS
                            and self.extension.status()['paired']):
                        raise ValueError('你的 Edge 没有连上 Wise（扩展离线）。打开 Edge 后我会自动重试。')
                if urlsplit(url).scheme == 'https' and self.extension.available(site):
                    load = reserve(self.db, site, url)
                    try:
                        data = await self.extension.read(site, url, links)
                    except (ConnectionError, TimeoutError):
                        data = {'status': 'error'}
                    if data.get('status') == 'denied':
                        raise ValueError(str(data.get('error', '扩展已停止此次读取'))[:500])
                    if data.get('status') in ('ok', 'needs_user'):
                        target = data.get('url', url)
                        if find_site(self.db, target) != self.db.get('browser_sites', site['id']):
                            raise ValueError('扩展跳转目标不在原网站内，已停止读取')
                        if reason := self.sentinel.check_egress(target):
                            raise ValueError(reason)
                        if not retry and (reason := denial(self.db, target)):
                            raise ValueError(reason)
                        text = str(data.get('text', ''))[:48000]
                        issue = needs_user(target, text, bool(data.get('verification')))
                        if data['status'] == 'needs_user' or issue:
                            if retry:
                                self.db.update('browser_loads', load, outcome='needs_user')
                                return ('DENIED: ' + site['domain'] + ' 仍需要你在 Edge 里登录或验证（标签页已打开）。'
                                        '处理好就行，我 5 分钟后会自己再试。')
                            await self._blocked(site['id'], issue or '需要登录或安全验证')
                            raise ValueError('请在你的浏览器标签页中自行处理，完成后关闭该标签页，我会自动继续')
                        title = str(data.get('title', ''))[:500]
                        body = f'# {title}\n{text}'
                        if links:
                            lines, seen = [], set()
                            for link in data.get('links', [])[:300]:
                                href = str(link.get('url', ''))
                                if urlsplit(href).scheme in ('http', 'https') and href not in seen:
                                    label = re.sub(r'\s+', ' ', str(link.get('text', ''))).strip()[:120] or '(no text)'
                                    lines.append('- ' + label + ': ' + href[:4000])
                                    seen.add(href)
                            body = f'# {title}\n' + (f'Links on this page ({len(lines)}):\n' + '\n'.join(lines)
                                                      if lines else 'No links on this page.')
                        self.db.update('browser_loads', load, outcome='ok')
                        if retry:
                            self.db.update('browser_sites', site['id'], state='ok', state_reason='')
                            self.bus.publish('browser')
                            asyncio.get_running_loop().create_task(
                                self._resume_site(self.db.get('browser_sites', site['id'])))
                        return f'Extension {target}\n' + clip(body, max(6000, connectors.NESTED_FETCH_CHARS.get()))
                    # Keep the extension's own reason: without it a failed read can't be told from a closed browser.
                    error = str(data.get('error') or 'no answer')
                    self.db.update('browser_loads', load, outcome=('extension_error: ' + error)[:200])
                    if retry or site['domain'] in BLOCKS_HEADLESS:
                        # The headless Chrome below is sent to verification pages by these sites, which would then
                        # stop the site for a login the user has already done in Edge.
                        raise ValueError('你的 Edge 没能读取这个页面：' + error[:300])
                    # A timed-out worker might already have opened the page. Charge both attempts and
                    # retain the interval before Playwright; unavailable extensions never consume a slot.
                    remaining = INTERVAL - (self.db.clock.now() - self.db.get('browser_sites', site['id'])['last_load'])
                    if remaining > 0:
                        await asyncio.sleep(remaining)
                    load = reserve(self.db, site, url)
                if not self.context:
                    await self._launch()
                load = load or reserve(self.db, site, url)
                self._site_id, self._requested_url, self._route_error = site["id"], url, ""
                page = self._page = await self.context.new_page()
                async with asyncio.timeout(15):
                    response = await self._navigate(page, url)
                    await self._inspect(page, site["id"])
                    for _ in range(3):
                        await asyncio.sleep(0.5)
                        await self._inspect(page, site["id"])
                        await page.evaluate("window.scrollBy(0, window.innerHeight)")
                    await asyncio.sleep(0.5)
                    text = await self._inspect(page, site["id"])
                    title = await page.title()
                    body = connectors.page_links(await page.content(), page.url) if links else f"# {title}\n{text}"
                    result = f"HTTP {response.status if response else 200} {page.url}\n" + clip(
                        body, max(6000, connectors.NESTED_FETCH_CHARS.get()))
                self.db.update("browser_loads", load, outcome="ok")
                return result
            except Exception as exc:
                if load:
                    state = self.db.get("browser_sites", site["id"])
                    self.db.update("browser_loads", load, outcome="needs_user" if state and state["state"] == "needs_user" else "error")
                # On a retry the site is still stopped; its stop message would hide what actually went wrong.
                return "ERROR: " + ((not retry and denial(self.db, url)) or self._route_error or str(exc)
                                    or "后台浏览器读取超时（最多 15 秒）")
            finally:
                if self.context:
                    # Also discard blank popups: nothing from a completed read may keep running in the background.
                    await asyncio.gather(*(p.close() for p in self.context.pages), return_exceptions=True)
                self._page = None
                self.bus.publish("browser")

    async def open_window(self, site: dict):
        """The user's own window to log in or pass a check: plain Chrome on Wisp's profile, nothing driving it.
        Found 2026-12-09: the first version opened it under automation with the background read's request guard,
        so the login page's other resources were blocked, it timed out and the window closed at once. Whether
        Boss accepts the subsequent headless login has not been established. The login stays in the
        profile, which the background reads then use. Background reads wait until the window is closed."""
        async with self.lock:
            site = self.db.get("browser_sites", site["id"])
            if not site:
                raise ValueError("网站已删除")
            if self.visible:
                raise ValueError("请先关闭当前登录 / 验证窗口")
            url = "https://www." + site["domain"] + "/" if site["domain"].count(".") == 1 else \
                "https://" + site["domain"] + "/"
            if reason := self.sentinel.check_egress(url):
                raise ValueError(reason)
            await self._close_context()  # the profile can be open in one Chrome at a time
            if not _OWNER.acquire(blocking=False):
                raise ValueError("后台浏览器正被另一个会话使用")
            try:
                self.profile.mkdir(parents=True, exist_ok=True)
                proc = await PLAIN_CHROME(self.profile, url)
            except BaseException:
                _OWNER.release()
                raise
            self._owns = True
            self.visible = True
            self.db.insert("browser_loads", site_id=site["id"], ts=self.db.clock.now(), url=url, outcome="user_window")
            self.bus.publish("browser")
            self._watch = asyncio.create_task(self._window_closed(proc, site['id']))

    async def _window_closed(self, proc, site_id):
        completed = False
        try:
            completed = await proc.wait() == 0
        finally:
            if self._owns and self.context is None:
                self._owns = False
                _OWNER.release()
            self.visible = False
            self.bus.publish("browser")
        if completed:
            await self.handled(site_id)

    async def handled(self, site_id: int):
        async with self.lock:
            if self.visible:
                raise ValueError("请先处理并关闭登录 / 验证窗口")
            site = self.db.get('browser_sites', site_id)
            if not site or site['state'] == 'paused':
                return
            self.db.update("browser_sites", site_id, state="ok", state_reason="")
            self.bus.publish("browser")
        await self._resume_site(self.db.get('browser_sites', site_id))


async def h_read(ctx, args):
    return await ctx.db.browser.read(args["url"], links=bool(args.get("links")))
