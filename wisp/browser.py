"""User-authorised, read-only Chrome. No agent-facing interaction or account management API.

Every network request (including redirects and resources) stays inside the user's whitelist.
Only the user may log in, in a separate visible session using Wisp's dedicated profile.
"""
from __future__ import annotations

import asyncio
import importlib.util
import re
import threading
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit

from . import connectors, handoff
from .clip import clip
from .lang import say

INTERVAL = 15
RETENTION = 14 * 86400
_OWNER = threading.Lock()  # one persistent context in this process, including visible login
VERIFY_PHRASES = ("安全验证", "请完成验证", "登录后查看", "请先登录", "扫码登录后", "拖动滑块",
                  "访问异常", "人机验证", "security verification", "verify you are human")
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
        return "这个网站需要你先处理，请在连接页打开窗口，处理后点「已处理」"
    if site["state"] != "ok":
        return "这个网站已暂停，请在连接页恢复"
    return None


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

    async def _blocked(self, site_id: int, reason: str):
        # Atomic state transition makes notification once per incident, even with several blocked requests.
        changed = self.db.execute("UPDATE browser_sites SET state='needs_user', state_reason=? "
                                  "WHERE id=? AND state='ok'", (reason, site_id)).rowcount
        if not changed:
            return
        site = self.db.get("browser_sites", site_id)
        text = say(self.db,
                   f"Browser access to {site['domain']} has stopped. Open its window on Connections to log in or "
                   "verify, then mark it handled. Wisp will not handle verification or contact HR.",
                   f"后台浏览器已停止访问 {site['domain']}。请在连接页打开窗口，自己登录或完成验证后点「已处理」。Wisp 不处理验证，也不会联系 HR。")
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
        issue = needs_user(page.url, text, slider)
        if issue:
            await self._blocked(site_id, issue)
            raise ValueError("这个网站需要你先处理，已停止访问并通知你")
        if reason := denial(self.db, page.url):
            raise ValueError(reason)
        return text

    async def read(self, url: str, links=False) -> str:
        async with self.lock:
            if reason := denial(self.db, url):
                return "DENIED: " + reason
            if self.visible:
                return "DENIED: 登录 / 验证窗口尚未关闭，请处理并关闭窗口后点「已处理」"
            if reason := self.sentinel.check_egress(url):
                return "DENIED: " + reason
            site = find_site(self.db, url)
            load = page = None
            try:
                if not self.context:
                    await self._launch()
                load = reserve(self.db, site, url)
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
                return "ERROR: " + (denial(self.db, url) or self._route_error or str(exc) or "后台浏览器读取超时（最多 15 秒）")
            finally:
                if self.context:
                    # Also discard blank popups: nothing from a completed read may keep running in the background.
                    await asyncio.gather(*(p.close() for p in self.context.pages), return_exceptions=True)
                self._page = None
                self.bus.publish("browser")

    async def open_window(self, site: dict):
        async with self.lock:
            site = self.db.get("browser_sites", site["id"])
            if not site:
                raise ValueError("网站已删除")
            if self.visible:
                raise ValueError("请先关闭当前登录 / 验证窗口")
            url = "https://" + site["domain"] + "/"
            if reason := self.sentinel.check_egress(url):
                raise ValueError(reason)
            load = reserve(self.db, site, url)
            await self._close_context()
            try:
                await self._launch(visible=True)
                page = await self.context.new_page()
                async with asyncio.timeout(15):
                    await self._navigate(page, url)
            except BaseException:
                await self._close_context()
                self.visible = False
                self.db.update("browser_loads", load, outcome="error")
                raise
            self.db.update("browser_loads", load, outcome="user_window")
            self._watch = asyncio.create_task(self._window_closed())

    async def _window_closed(self):
        try:
            while self.context and self.context.pages:
                await asyncio.sleep(0.25)
            async with self.lock:
                await self._close_context()
                self.visible = False
                self.bus.publish("browser")
        except asyncio.CancelledError:
            raise

    async def handled(self, site_id: int):
        async with self.lock:
            if self.visible:
                raise ValueError("请先处理并关闭登录 / 验证窗口")
            self.db.update("browser_sites", site_id, state="ok", state_reason="")
            self.bus.publish("browser")


async def h_read(ctx, args):
    return await ctx.db.browser.read(args["url"], links=bool(args.get("links")))
