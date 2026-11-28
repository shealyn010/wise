"""Local Settings API and application lifecycle for opt-in channels."""
import os
import re

from fastapi import Body, HTTPException

from .storage import PrivateStore
from .telegram import Telegram


class Channels:
    def __init__(self, cfg, agent):
        self.cfg, self.agent = cfg, agent
        self.telegram_store = PrivateStore(cfg.data_dir, 'telegram')
        self.telegram = None

    def settings(self):
        data = self.telegram_store.data
        allowed = os.environ.get('WISP_TELEGRAM_ALLOWED')
        return {'telegram': {
            'configured': bool(os.environ.get('WISP_TELEGRAM_TOKEN') or data.get('token')),
            'allowed': [s.strip() for s in allowed.split(',') if s.strip()] if allowed is not None else data.get('allowed', []),
            'mode': os.environ.get('WISP_TELEGRAM_THREAD', data.get('mode', 'side')),
            'running': self.telegram is not None,
            'environment': bool(os.environ.get('WISP_TELEGRAM_TOKEN'))}}

    async def start(self):
        s = self.settings()['telegram']
        token = os.environ.get('WISP_TELEGRAM_TOKEN') or self.telegram_store.data.get('token')
        if token:
            self.telegram = Telegram(self.agent, self.telegram_store, token, s['allowed'], s['mode'])
            self.telegram.start()

    async def stop(self):
        if self.telegram:
            await self.telegram.stop()
            self.telegram = None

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
            await self.stop()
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
            await self.start()
            return self.settings()

        @app.post('/api/channels/telegram/pair')
        async def pair():
            if not self.telegram:
                raise HTTPException(409, 'Configure a Telegram token first')
            if 'WISP_TELEGRAM_ALLOWED' in os.environ:
                raise HTTPException(409, 'Remove WISP_TELEGRAM_ALLOWED to manage pairing in Settings')
            return {'code': self.telegram.pair_code(), 'expires_in': 300}
