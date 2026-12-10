"""Loopback-only, paired MV3 transport. No agent API for granting sites or pairing."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import re
import secrets
import time
from urllib.parse import urlsplit

from fastapi import Body, HTTPException, Request
from fastapi.responses import JSONResponse


class ExtensionBridge:
    def __init__(self, browser):
        self.browser, self.db, self.bus = browser, browser.db, browser.bus
        self.db.execute("CREATE TABLE IF NOT EXISTS browser_extension (id INTEGER PRIMARY KEY, token_hash TEXT, origin TEXT)")
        self.db.execute('CREATE TABLE IF NOT EXISTS browser_extension_tabs (id TEXT PRIMARY KEY, site_id INTEGER)')
        self.code_hash, self.code_until, self.attempts = '', 0, 0
        self.seen = 0
        self.granted = set()
        self.jobs, self.waiters, self.tickets = {}, {}, {}
        self.changed = asyncio.Event()

    def status(self):
        pair = self.db.one('SELECT * FROM browser_extension WHERE id=1')
        return {'paired': bool(pair), 'online': bool(pair and time.monotonic() - self.seen < 65),
                'state': ('online' if time.monotonic() - self.seen < 65 else 'offline') if pair else 'unpaired',
                'authorized': sorted(self.granted) if pair else []}

    def available(self, site):
        return self.status()['online'] and site['domain'] in self.granted

    def remove_site(self, site):
        self.granted.discard(site['domain'])
        self.db.execute('DELETE FROM browser_extension_tabs WHERE site_id=?', (site['id'],))
        for jid, job in list(self.jobs.items()):
            if job['site_id'] == site['id']:
                self.jobs.pop(jid, None)
        self.tickets = {jid: sid for jid, sid in self.tickets.items() if sid != site['id']}

    def unpair(self):
        self.db.execute('DELETE FROM browser_extension')
        self.code_hash, self.code_until, self.seen = '', 0, 0
        self.granted.clear()
        self.jobs.clear()
        self.tickets.clear()
        self.db.execute('DELETE FROM browser_extension_tabs')
        for future in self.waiters.values():
            if not future.done():
                future.set_exception(ConnectionError('扩展已解除配对'))
        self.changed.set()
        self.bus.publish('browser')

    def make_code(self):
        code = secrets.token_hex(6).upper()
        self.code_hash, self.code_until, self.attempts = self.digest(code), time.monotonic() + 300, 0
        return {'code': code, 'expires_in': 300}

    @staticmethod
    def digest(value):
        return hashlib.sha256(value.encode()).hexdigest()

    def pair(self, code, origin):
        self.attempts += 1
        if (self.attempts > 10 or time.monotonic() >= self.code_until or not isinstance(code, str)
                or not hmac.compare_digest(self.digest(code.strip().upper()), self.code_hash)):
            raise HTTPException(403, '配对码无效或已过期，请在 Wisp 重新生成')
        self.unpair()
        token = secrets.token_urlsafe(32)
        self.db.execute('INSERT INTO browser_extension(id,token_hash,origin) VALUES(1,?,?)',
                        (self.digest(token), origin))
        return {'token': token}

    def authenticate(self, request):
        pair = self.db.one('SELECT * FROM browser_extension WHERE id=1')
        token = request.headers.get('authorization', '').removeprefix('Bearer ')
        if not pair or not hmac.compare_digest(self.digest(token), pair['token_hash']) or request.headers.get('origin') != pair['origin']:
            raise HTTPException(401, '扩展未配对或令牌失效')

    def enqueue(self, kind, site, url=None, links=False):
        jid = secrets.token_hex(16)
        self.jobs[jid] = {'id': jid, 'kind': kind, 'domain': site['domain'], 'site_id': site['id'],
                          'url': url or 'https://' + site['domain'] + '/', 'links': links, 'issued': False,
                          'created': time.monotonic()}
        self.changed.set()
        return jid

    async def read(self, site, url, links):
        jid = self.enqueue('read', site, url, links)
        future = self.waiters[jid] = asyncio.get_running_loop().create_future()
        try:
            return await asyncio.wait_for(future, 45)  # page load (15 s) + waiting for its text to settle (~11 s)
        finally:
            self.jobs.pop(jid, None)
            self.waiters.pop(jid, None)

    async def poll(self, granted):
        sites = self.db.all('SELECT * FROM browser_sites')
        self.granted = {s['domain'] for s in sites if s['domain'] in granted}
        self.seen = time.monotonic()
        self.bus.publish('browser')
        if not any(not j['issued'] for j in self.jobs.values()):
            self.changed.clear()
            try:
                await asyncio.wait_for(self.changed.wait(), 20)
            except TimeoutError:
                pass
        jobs = []
        for jid, job in list(self.jobs.items()):
            site = self.db.get('browser_sites', job['site_id'])
            if job['created'] < time.monotonic() - 300:
                self.jobs.pop(jid, None)
                continue
            if not site or site['domain'] != job['domain'] or site['state'] == 'paused':
                continue
            if not job['issued']:
                job['issued'] = True
                jobs.append({k: v for k, v in job.items() if k not in ('issued', 'created')})
        return {'jobs': jobs, 'sites': [s['domain'] for s in sites]}

    async def result(self, jid, result):
        job = self.jobs.get(jid)
        if not job:
            raise HTTPException(404, '任务已结束')
        if not job['issued']:
            raise HTTPException(409, '任务尚未领取')
        if job['kind'] == 'authorize' and result.get('status') == 'error' and job.get('opened'):
            site = self.db.get('browser_sites', job['site_id'])
            if site and site['state'] != 'paused':
                self.db.update('browser_sites', site['id'], state=job['previous_state'], state_reason=job['previous_reason'])
        # A completion ticket belongs only to a tab Wisp asked the extension to open.
        if result.get('status') == 'needs_user':
            self.tickets[jid] = job['site_id']
            self.db.execute('INSERT OR REPLACE INTO browser_extension_tabs(id,site_id) VALUES(?,?)', (jid, job['site_id']))
        if jid in self.waiters:
            future = self.waiters[jid]
            if not future.done():
                future.set_result(result)
        else:
            self.jobs.pop(jid, None)
        self.bus.publish('browser')

    async def closed(self, jid):
        ticket = self.db.one('SELECT site_id FROM browser_extension_tabs WHERE id=?', (jid,))
        if ticket is None:
            return  # duplicate close reports are idempotent
        sid = ticket['site_id']
        self.db.execute('DELETE FROM browser_extension_tabs WHERE id=?', (jid,))
        # A result may arrive immediately before the close event; let the read mark needs_user first.
        while jid in self.waiters:
            await asyncio.sleep(0.05)  # not 0: a busy loop would pin a CPU core until the read finishes
        try:
            if self.db.get('browser_sites', sid):
                await self.browser.handled(sid)
        except BaseException:
            self.db.execute('INSERT OR REPLACE INTO browser_extension_tabs(id,site_id) VALUES(?,?)', (jid, sid))
            raise
        self.tickets.pop(jid, None)


def routes(app, bridge):
    @app.middleware('http')
    async def extension_guard(request: Request, call_next):
        path = request.url.path
        if not (path.startswith('/api/browser/extension') or path.startswith('/bridge/')):
            return await call_next(request)
        try:
            peer = ipaddress.ip_address(request.client.host)
            hostname = urlsplit(str(request.url)).hostname
            local = peer.is_loopback and (hostname == 'localhost' or ipaddress.ip_address(hostname).is_loopback)
        except (ValueError, AttributeError):
            local = False
        if not local:
            return JSONResponse({'detail': '只接受回环地址'}, status_code=403)
        if path.startswith('/bridge/'):
            origin = request.headers.get('origin', '')
            if not re.fullmatch(r'chrome-extension://[a-p]{32}', origin):
                return JSONResponse({'detail': '只接受扩展请求'}, status_code=403)
            if request.method == 'OPTIONS':
                response = JSONResponse({})
            else:
                if path != '/bridge/pair':
                    try:
                        bridge.authenticate(request)
                    except HTTPException as exc:
                        return JSONResponse({'detail': exc.detail}, status_code=exc.status_code)
                if int(request.headers.get('content-length', '0')) > 250000:
                    return JSONResponse({'detail': '结果过大'}, status_code=413)
                response = await call_next(request)
                if path != '/bridge/pair':
                    try:
                        bridge.authenticate(request)  # pairing may have been revoked during the long poll
                    except HTTPException as exc:
                        return JSONResponse({'detail': exc.detail}, status_code=exc.status_code)
            response.headers.update({'Access-Control-Allow-Origin': origin, 'Vary': 'Origin',
                                     'Access-Control-Allow-Methods': 'POST, OPTIONS',
                                     'Access-Control-Allow-Headers': 'Authorization, Content-Type',
                                     'Access-Control-Allow-Private-Network': 'true'})
            return response
        return await call_next(request)

    @app.get('/api/browser/extension/status')
    def status():
        return bridge.status()

    @app.post('/api/browser/extension/code')
    def code():
        return bridge.make_code()

    @app.post('/api/browser/extension/unpair')
    async def unpair():
        bridge.unpair()
        return {'ok': True}

    @app.post('/bridge/pair')
    async def pair(request: Request, data: dict = Body(...)):
        return bridge.pair(data.get('code'), request.headers['origin'])

    @app.post('/bridge/poll')
    async def poll(data: dict = Body(...)):
        granted = data.get('granted', [])
        if not isinstance(granted, list) or any(not isinstance(v, str) for v in granted):
            raise HTTPException(400, 'granted must be a list of domains')
        return await bridge.poll(granted)

    @app.post('/bridge/sites')
    def sites():
        return {'sites': [s['domain'] for s in bridge.db.all('SELECT domain FROM browser_sites WHERE state!=\'paused\'')],
                'jobs': list(bridge.jobs)}

    @app.post('/bridge/login')
    async def login(data: dict = Body(...)):
        from .browser import reserve
        # Only the extension's own permission button calls this, after native permission was granted.
        async with bridge.browser.lock:
            site = bridge.db.one('SELECT * FROM browser_sites WHERE domain=?', (data.get('domain'),))
            if not site or site['state'] == 'paused':
                raise HTTPException(403, '网站未添加或已暂停')
            jid = data.get('id')
            if jid:
                job = bridge.jobs.get(jid)
                if (not job or job['kind'] != 'authorize' or job['site_id'] != site['id'] or job['domain'] != site['domain'] or job.get('opened')
                        or time.monotonic() - job['created'] > 300):
                    raise HTTPException(409, '授权请求已失效，请回到 Wisp 重新打开')
            else:
                jid = bridge.enqueue('authorize', site)
                job = bridge.jobs[jid]
                job['issued'] = True
            if reason := bridge.browser.sentinel.check_egress(job['url']):
                raise HTTPException(403, reason)
            try:
                load = reserve(bridge.db, site, job['url'])
            except ValueError as exc:
                raise HTTPException(429, str(exc)) from None
            bridge.db.update('browser_loads', load, outcome='user_window')
            job['opened'] = True
            job['previous_state'], job['previous_reason'] = site['state'], site['state_reason']
            bridge.db.update('browser_sites', site['id'], state='needs_user', state_reason='请自行完成登录或验证，然后关闭浏览器登录标签页')
            return {'id': jid, 'url': job['url']}

    @app.post('/bridge/result/{jid}')
    async def result(jid: str, data: dict = Body(...)):
        await bridge.result(jid, data)
        return {'ok': True}

    @app.post('/bridge/closed/{jid}')
    async def closed(jid: str):
        await bridge.closed(jid)
        return {'ok': True}
