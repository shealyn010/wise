"""Local Settings API and application lifecycle for opt-in channels."""
import os
import re

from fastapi import Body, HTTPException

from .storage import PrivateStore
from .telegram import Telegram
from .qq import QQ


class Channels:
    def __init__(self, cfg, agent):
        self.cfg, self.agent = cfg, agent
        self.telegram_store = PrivateStore(cfg.data_dir, 'telegram')
        self.qq_store = PrivateStore(cfg.data_dir, 'qq')
        self.telegram = None
        self.qq = None

    def settings(self):
        data = self.telegram_store.data
        allowed = os.environ.get('WISP_TELEGRAM_ALLOWED')
        qq_data = self.qq_store.data
        qq_allowed = os.environ.get('WISP_QQ_ALLOWED')
        return {'qq': {
            'configured': bool((os.environ.get('WISP_QQ_APP_ID') or qq_data.get('app_id')) and
                               (os.environ.get('WISP_QQ_SECRET') or qq_data.get('secret'))),
            'app_id': os.environ.get('WISP_QQ_APP_ID', qq_data.get('app_id', '')),
            'allowed': [s.strip() for s in qq_allowed.split(',') if s.strip()] if qq_allowed is not None else qq_data.get('allowed', []),
            'mode': os.environ.get('WISP_QQ_THREAD', qq_data.get('mode', 'side')),
            'sandbox': os.environ.get('WISP_QQ_SANDBOX', str(qq_data.get('sandbox', False))).lower() == 'true',
            'running': self.qq is not None and bool(self.qq.tasks) and not self.qq.tasks[0].done(),
            'environment': bool(os.environ.get('WISP_QQ_SECRET')),
            'approvals': 'desktop'}, 'telegram': {
            'configured': bool(os.environ.get('WISP_TELEGRAM_TOKEN') or data.get('token')),
            'allowed': [s.strip() for s in allowed.split(',') if s.strip()] if allowed is not None else data.get('allowed', []),
            'mode': os.environ.get('WISP_TELEGRAM_THREAD', data.get('mode', 'side')),
            'running': self.telegram is not None,
            'environment': bool(os.environ.get('WISP_TELEGRAM_TOKEN'))}}

    async def start(self):
        await self.start_telegram()
        await self.start_qq()

    async def start_telegram(self):
        s = self.settings()['telegram']
        token = os.environ.get('WISP_TELEGRAM_TOKEN') or self.telegram_store.data.get('token')
        if token:
            self.telegram = Telegram(self.agent, self.telegram_store, token, s['allowed'], s['mode'])
            self.telegram.start()

    async def stop(self):
        await self.stop_telegram()
        await self.stop_qq()

    async def stop_telegram(self):
        if self.telegram:
            await self.telegram.stop()
            self.telegram = None

    async def start_qq(self):
        s = self.settings()['qq']
        secret = os.environ.get('WISP_QQ_SECRET') or self.qq_store.data.get('secret')
        if s['configured']:
            self.qq = QQ(self.agent, self.qq_store, s['app_id'], secret, s['allowed'], s['mode'], sandbox=s['sandbox'])
            self.qq.start()

    async def stop_qq(self):
        if self.qq:
            await self.qq.stop()
            self.qq = None

    def routes(self, app):
        @app.get('/api/channels')
        async def settings():
            return self.settings()

        @app.put('/api/channels/telegram')
        async def configure(data: dict = Body(...)):
            allowed = data.get('allowed', [])
            token, mode = data.get('token'), data.get('mode', 'side')
            if (not isinstance(allowed, list) or len(allowed) > 100 or
                    any(not isinstance(x, str) or not re.fullmatch(r'[1-9][0-9]{0,19}', x) for x in allowed)
                    or mode not in ('side', 'main') or
                    token is not None and (not isinstance(token, str) or len(token) > 256 or any(c.isspace() for c in token))):
                raise HTTPException(400, 'Invalid Telegram configuration')
            if token is not None and token and not re.fullmatch(r'[0-9]+:[A-Za-z0-9_-]+', token):
                raise HTTPException(400, 'Invalid Telegram token format')
            await self.stop_telegram()
            target = self.telegram_store.data
            if token is not None:
                if target.get('token') != token:
                    target.pop('offset', None)
                    target.pop('mappings', None)
                target['token'] = token
            if target.get('mode', 'side') != mode:
                target.pop('mappings', None)
            target.update(allowed=allowed, mode=mode)
            self.telegram_store.save()
            await self.start_telegram()
            return self.settings()

        @app.post('/api/channels/telegram/pair')
        async def pair():
            if not self.telegram:
                raise HTTPException(409, 'Configure a Telegram token first')
            if 'WISP_TELEGRAM_ALLOWED' in os.environ:
                raise HTTPException(409, 'Remove WISP_TELEGRAM_ALLOWED to manage pairing in Settings')
            return {'code': self.telegram.pair_code(), 'expires_in': 300}

        @app.put('/api/channels/qq')
        async def configure_qq(data: dict = Body(...)):
            allowed = data.get('allowed', [])
            app_id, secret = data.get('app_id', ''), data.get('secret')
            mode, sandbox = data.get('mode', 'side'), data.get('sandbox', False)
            if (not isinstance(app_id, str) or app_id and not re.fullmatch(r'[0-9]{1,30}', app_id)
                    or not isinstance(allowed, list) or len(allowed) > 100
                    or any(not isinstance(x, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', x) for x in allowed)
                    or mode not in ('side', 'main') or not isinstance(sandbox, bool)
                    or secret is not None and (not isinstance(secret, str) or len(secret) > 512 or any(c.isspace() for c in secret))):
                raise HTTPException(400, 'Invalid QQ configuration')
            await self.stop_qq()
            target = self.qq_store.data
            if target.get('app_id') != app_id or target.get('mode', 'side') != mode or target.get('sandbox', False) != sandbox:
                target.pop('mappings', None)
                target.pop('seen', None)
            target.update(app_id=app_id, allowed=allowed, mode=mode, sandbox=sandbox)
            if secret is not None:
                target['secret'] = secret
            self.qq_store.save()
            await self.start_qq()
            return self.settings()
