"""Official QQ C2C WebSocket gateway. All approvals stay in the desktop app."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from urllib.parse import quote, urlsplit

import httpx

from .storage import protect_logs, unprotect_logs

API = 'https://api.bot.qq.com'
GATEWAY_HOSTS = {'api.bot.qq.com', 'sandbox.api.bot.qq.com', 'api.sgroup.qq.com', 'sandbox.api.sgroup.qq.com'}


def safe_gateway(url):
    try:
        u = urlsplit(url)
        return u.scheme == 'wss' and u.hostname in GATEWAY_HOSTS and u.port in (443, None) and not u.username and not u.password
    except (TypeError, ValueError):
        return False


def plain(text):
    # QQ has no documented preview-disable field on text messages. Break URL syntax instead.
    return re.sub(r'(?i)(?:https?://|www\.)[^\s<>]+',
                  lambda m: m[0].replace(':', '[:]').replace('.', '[.]'), text)


class QQ:
    def __init__(self, agent, store, app_id, secret, allowed, mode='side', *, client=None, gateway=None, sandbox=False):
        self.agent, self.db, self.bus = agent, agent.db, agent.bus
        self.store, self.app_id, self.secret = store, app_id, secret
        self.allowed, self.mode = set(allowed), mode
        self.base = 'https://sandbox.api.bot.qq.com' if sandbox else API
        self.client = client or httpx.AsyncClient(timeout=30, follow_redirects=False)
        self.gateway_factory = gateway
        self.access_token, self.token_until = '', 0
        self.token_lock = asyncio.Lock()
        self.log_filter = protect_logs([secret])
        self.gateway_logger = logging.getLogger('wisp.qq.gateway')
        self.gateway_logger.addFilter(self.log_filter[0])
        self.session, self.seq = None, None
        self.tasks, self.queue = [], None
        self.replies = {}
        self.seen = dict.fromkeys(store.data.get('seen', []))

    def redact(self, text):
        text = self.agent.sentinel.redact_secrets(str(text))
        for value in (self.secret, self.access_token):
            if value:
                text = text.replace(value, '[channel credential]')
        return text

    async def token(self, force=False):
        async with self.token_lock:
            if not force and time.monotonic() < self.token_until:
                return self.access_token
            r = await self.client.post(API + '/app/getAppAccessToken', json={'appId': self.app_id, 'clientSecret': self.secret})
            data = r.json()
            if r.status_code != 200 or data.get('code') or not data.get('access_token'):
                raise RuntimeError('QQ authentication failed')
            self.access_token = data['access_token']
            self.log_filter[0].values.append(self.access_token)
            ttl = float(data['expires_in'])
            self.token_until = time.monotonic() + max(1, ttl - min(55, ttl / 2))
            return self.access_token

    async def api(self, method, path, body=None):
        for attempt in range(2):
            token = await self.token(force=attempt == 1)
            r = await self.client.request(method, self.base + path,
                                          headers={'Authorization': 'QQBot ' + token, 'X-Union-Appid': self.app_id}, json=body)
            if r.status_code == 401 and attempt == 0:
                continue
            data = r.json()
            if not 200 <= r.status_code < 300 or data.get('code'):
                raise RuntimeError('QQ API request failed')
            return data

    def mapping(self, user):
        if user not in self.allowed:
            return None
        tid = self.store.data.get('mappings', {}).get(user)
        row = self.db.get('threads', tid) if tid else None
        return tid if row and not row['archived'] else None

    def thread(self, user):
        tid = self.mapping(user)
        if tid:
            return tid
        tid = self.db.main_thread_id if self.mode == 'main' else self.db.insert(
            'threads', title=f'QQ · {user}', kind='side', created=self.db.clock.now())
        self.store.data.setdefault('mappings', {})[user] = tid
        self.store.save()
        self.bus.publish('threads')
        return tid

    async def dispatch(self, event):
        if event.get('t') != 'C2C_MESSAGE_CREATE':
            return  # groups and INTERACTION_CREATE cannot approve anything
        d = event.get('d', {})
        user = d.get('author', {}).get('user_openid')
        if user not in self.allowed:
            self.db.log('channel_drop', 'QQ: dropped non-allowlisted sender')
            return
        if (d.get('author', {}).get('bot') or d.get('message_type', 0) != 0 or d.get('attachments')
                or d.get('msg_elements') or d.get('ark_data')):
            return
        text, mid = d.get('content'), d.get('id')
        if not isinstance(text, str) or not text.strip() or len(text) > 20000 or not isinstance(mid, str) or not mid:
            return
        indexes = [x for x in d.get('message_scene', {}).get('ext', []) if isinstance(x, str) and x.startswith('msg_idx=')]
        key = json.dumps([user, mid, indexes], separators=(',', ':'))
        if key in self.seen:
            return
        tid = self.thread(user)
        self.replies[user] = {'id': mid, 'seq': 0, 'until': time.monotonic() + 3600}
        await self.agent.send(tid, self.redact(text.strip()))
        self.seen[key] = None
        self.seen = dict.fromkeys(list(self.seen)[-1000:])
        self.store.data['seen'] = list(self.seen)
        self.store.save()

    async def send(self, user, text):
        if not self.mapping(user):
            return
        text = plain(self.redact(text)) or '…'
        for i in range(0, len(text), 1500):
            body = {'msg_type': 0, 'content': text[i:i + 1500]}
            reply = self.replies.get(user)
            if reply and reply['until'] > time.monotonic() and reply['seq'] < 4:
                reply['seq'] += 1
                body.update(msg_id=reply['id'], msg_seq=reply['seq'])
            await self.api('POST', '/v2/users/' + quote(user, safe='') + '/messages', body)

    async def forward(self, event):
        message, approval = event.get('message'), event.get('approval')
        tid = message.get('thread_id') if message else approval.get('thread_id') if approval else None
        if tid is None:
            return
        for user in list(self.store.data.get('mappings', {})):
            if self.mapping(user) != tid:
                continue
            if approval and approval['status'] == 'pending':
                await self.send(user, f"Approval #{approval['id']}: please approve in the desktop app. 请在桌面端审批。")
            if message and message['role'] == 'agent' and message['kind'] in ('text', 'notice', 'proactive', 'options'):
                text = message['content']
                if message['kind'] == 'options':
                    text += '\n' + '\n'.join(message.get('meta', {}).get('options', []))
                await self.send(user, text)

    async def gateway_once(self):
        token = await self.token()
        url = (await self.api('GET', '/gateway'))['url']
        if not safe_gateway(url):
            raise RuntimeError('QQ returned an unapproved gateway host')
        factory = self.gateway_factory
        if factory is None:
            # Already provided by uvicorn[standard]; never install a package at runtime.
            from websockets.asyncio.client import connect
            factory = lambda url: connect(url, logger=self.gateway_logger, max_size=1_000_000, open_timeout=15)
        async with factory(url) as ws:
            hello = json.loads(await asyncio.wait_for(ws.recv(), 15))
            if hello.get('op') != 10:
                raise RuntimeError('QQ gateway did not send HELLO')
            interval = max(.01, min(120, float(hello['d']['heartbeat_interval']) / 1000))
            if self.session:
                identify = {'op': 6, 'd': {'token': 'QQBot ' + token, 'session_id': self.session, 'seq': self.seq}}
            else:
                identify = {'op': 2, 'd': {'token': 'QQBot ' + token, 'intents': 1 << 25, 'shard': [0, 1]}}
            await ws.send(json.dumps(identify))
            next_beat, awaiting_ack = time.monotonic() + interval, False
            while True:
                now = time.monotonic()
                if now >= self.token_until:
                    return  # refresh credentials and resume
                if now >= next_beat:
                    if awaiting_ack:
                        raise RuntimeError('QQ heartbeat was not acknowledged')
                    await ws.send(json.dumps({'op': 1, 'd': self.seq}))
                    awaiting_ack, next_beat = True, now + interval
                try:
                    raw = await asyncio.wait_for(ws.recv(), max(.001, min(next_beat, self.token_until) - time.monotonic()))
                except asyncio.TimeoutError:
                    continue
                event = json.loads(raw)
                op = event.get('op')
                if op == 11:
                    awaiting_ack = False
                elif op == 1:
                    await ws.send(json.dumps({'op': 1, 'd': self.seq}))
                elif op == 7:
                    return
                elif op == 9:
                    self.session, self.seq = None, None
                    raise RuntimeError('QQ session invalid; reconnecting')
                elif op == 0:
                    if event.get('t') == 'READY':
                        self.session = event['d']['session_id']
                    await self.dispatch(event)
                    if event.get('s') is not None:
                        self.seq = event['s']

    async def run(self):
        delay = 1
        while True:
            try:
                await self.gateway_once()
                delay = 1
            except Exception as e:
                code = getattr(getattr(e, 'rcvd', None), 'code', None)
                if code in {4001, 4002, 4010, 4011, 4012, 4013, 4014, 4914, 4915}:
                    self.db.log('channel_error', f'QQ gateway closed ({code}); check account permissions in QQ platform')
                    return
                if code in {4006, 4007}:
                    self.session, self.seq = None, None
                self.db.log('channel_error', 'QQ connection failed; retrying')
            await asyncio.sleep(delay)
            delay = min(60, delay * 2)

    async def outgoing(self):
        while True:
            event = await self.queue.get()
            try:
                await self.forward(event)
            except Exception:
                self.db.log('channel_error', 'QQ delivery failed; review the desktop conversation')

    def start(self):
        self.queue = self.bus.subscribe()
        self.tasks = [asyncio.create_task(self.run()), asyncio.create_task(self.outgoing())]

    async def stop(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        if self.queue is not None:
            self.bus.unsubscribe(self.queue)
        await self.client.aclose()
        self.gateway_logger.removeFilter(self.log_filter[0])
        unprotect_logs(self.log_filter)
