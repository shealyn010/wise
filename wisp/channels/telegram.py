"""Telegram private chats, outbound-only long polling, signed out-of-band approvals."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import re
import secrets
import time

import httpx

from .storage import protect_logs, unprotect_logs
from ..sentinel import SCOPE_LABELS

SCOPES = ('once', 'run', 'task', 'goal', 'hour', 'always', 'deny')


def request_fingerprint(approval):
    # SQLite can reuse a deleted approval id. An old button must never authorize its replacement.
    fields = ('id', 'created', 'run_id', 'thread_id', 'task_id', 'goal_id', 'connector', 'method',
              'action_class', 'target', 'purpose', 'reason', 'params', 'options')
    data = {field: approval.get(field) for field in fields}
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


class Telegram:
    def __init__(self, agent, store, token, allowed, mode='side', *, client=None):
        self.agent, self.db, self.bus, self.sentinel = agent, agent.db, agent.bus, agent.sentinel
        self.store, self.token = store, token
        self.allowed = set(map(str, allowed))
        self.mode = mode
        self.key = store.key()
        self.client = client or httpx.AsyncClient(timeout=40, follow_redirects=False)
        self.log_filter = protect_logs([token])
        self.nonces = {}  # per-process: a restart invalidates all old buttons
        self.offset = int(store.data.get('offset', 0))
        self.tasks = []
        self.queue = None
        self.pairing = None
        self.pair_attempts = 0

    def redact(self, text):
        return self.sentinel.redact_secrets(str(text)).replace(self.token, '[channel credential]')

    async def api(self, method, **body):
        r = await self.client.post(f'https://api.telegram.org/bot{self.token}/{method}', json=body)
        if r.status_code != 200:
            raise RuntimeError('Telegram HTTP error')  # never include URL, body, or exception text
        data = r.json()
        if not data.get('ok'):
            raise RuntimeError('Telegram API rejected request')
        return data.get('result')

    async def send(self, chat, text, keyboard=None):
        text = self.redact(text) or '…'
        # Telegram's limit is UTF-16 code units. 1800 code points fit even with emoji.
        for i in range(0, len(text), 1800):
            body = dict(chat_id=int(chat), text=text[i:i + 1800], disable_web_page_preview=True,
                        link_preview_options={'is_disabled': True})
            if keyboard and i + 1800 >= len(text):
                body['reply_markup'] = {'inline_keyboard': keyboard}
            await self.api('sendMessage', **body)

    def pair_code(self):
        code = secrets.token_hex(8)
        self.pairing = (code, time.monotonic() + 300)
        self.pair_attempts = 0
        return code

    def mapping(self, chat):
        row = self.store.data.get('mappings', {}).get(str(chat))
        if not row or str(row['user']) not in self.allowed:
            return None
        thread = self.db.get('threads', row['thread'])
        return row if thread and not thread['archived'] else None

    def thread(self, chat, user):
        row = self.mapping(chat)
        if row:
            return row['thread']
        tid = self.db.main_thread_id if self.mode == 'main' else self.db.insert(
            'threads', title=f'Telegram · {user}', kind='side', created=self.db.clock.now())
        self.store.data.setdefault('mappings', {})[str(chat)] = {'user': str(user), 'thread': tid}
        self.store.save()
        self.bus.publish('threads')
        return tid

    async def handle(self, update):
        if 'callback_query' in update:
            cb = update['callback_query']
            valid = self.callback(cb)
            await self.api('answerCallbackQuery', callback_query_id=cb['id'],
                           text='Decision recorded' if valid else 'Invalid or expired button')
            return
        msg = update.get('message', {})
        user, chat = str(msg.get('from', {}).get('id', '')), msg.get('chat', {})
        text = msg.get('text', '')
        # No groups, forwarded messages, bot senders, edited posts, or impersonation via sender_chat.
        if (chat.get('type') != 'private' or str(chat.get('id')) != user or msg.get('from', {}).get('is_bot')
                or 'forward_origin' in msg or 'forward_from' in msg or 'sender_chat' in msg):
            return
        if text.startswith('/pair ') and self.pairing:
            code, expires = self.pairing
            self.pair_attempts += 1
            if self.pair_attempts <= 10 and time.monotonic() < expires and hmac.compare_digest(text[6:].strip(), code):
                self.pairing = None
                self.allowed.add(user)
                self.store.data['allowed'] = sorted(self.allowed)
                self.store.save()
                await self.send(user, 'Paired. Messages in this chat leave your machine via Telegram.')
                return
            if self.pair_attempts >= 10:
                self.pairing = None
            return
        if user not in self.allowed:
            self.db.log('channel_drop', 'Telegram: dropped non-allowlisted sender')
            return
        if not isinstance(text, str) or not text.strip() or len(text) > 20000:
            return
        tid = self.thread(user, user)
        await self.agent.send(tid, self.redact(text.strip()))

    def button(self, approval, scope, chat, user):
        now = time.monotonic()
        self.nonces = {n: v for n, v in self.nonces.items() if v[-1] > now}
        if len(self.nonces) >= 4096:
            self.nonces.clear()  # fail closed for old buttons
        nonce = secrets.token_hex(6)
        body = f"{approval['id']}.{SCOPES.index(scope)}.{nonce}"
        fingerprint = request_fingerprint(approval)
        signed = f'{body}|{chat}|{user}|{approval["thread_id"]}|{fingerprint}'
        mac = hmac.new(self.key, signed.encode(), hashlib.sha256).hexdigest()[:24]
        self.nonces[nonce] = (approval['id'], scope, str(chat), str(user), approval['thread_id'], fingerprint, now + 86400)
        return body + '.' + mac  # <= 64 bytes for SQLite ids

    def callback(self, cb):
        try:
            data = cb['data']
            if not isinstance(data, str) or len(data.encode()) > 64:
                return False
            aid, scope_idx, nonce, mac = data.split('.')
            if not re.fullmatch(r'[0-9a-f]{24}', mac):
                return False
            user = str(cb['from']['id'])
            chat_obj = cb['message']['chat']
            chat = str(chat_obj['id'])
            if user not in self.allowed or chat != user or chat_obj['type'] != 'private':
                return False
            row = self.mapping(chat)
            entry = self.nonces.get(nonce)
            if not row or not entry or entry[-1] < time.monotonic():
                return False
            scope = SCOPES[int(scope_idx)]
            if (int(aid), scope, chat, user, row['thread']) != entry[:5]:
                return False
            body = f'{aid}.{scope_idx}.{nonce}|{chat}|{user}|{row["thread"]}|{entry[5]}'
            expected = hmac.new(self.key, body.encode(), hashlib.sha256).hexdigest()[:24]
            if not hmac.compare_digest(mac, expected):
                return False
            approval = self.db.get('approvals', int(aid))
            if not approval or approval['status'] != 'pending' or approval['thread_id'] != row['thread']:
                return False
            if request_fingerprint(approval) != entry[5]:
                return False
            if scope != 'deny' and scope not in approval['options']:
                return False
            del self.nonces[nonce]  # consumed before deciding; no await between check and decide
            self.sentinel.decide(int(aid), scope != 'deny', scope if scope != 'deny' else 'once')
            return True
        except (KeyError, ValueError, IndexError, TypeError):
            return False

    async def forward(self, event):
        message = event.get('message')
        approval = event.get('approval')
        tid = message['thread_id'] if message else approval['thread_id'] if approval else None
        if tid is None:
            return
        for chat in list(self.store.data.get('mappings', {})):
            row = self.mapping(chat)
            if not row or row['thread'] != tid:
                continue
            if message and message['role'] == 'agent' and message['kind'] in ('text', 'notice', 'proactive', 'options'):
                text = message['content']
                if message['kind'] == 'options':
                    text += '\n' + '\n'.join(message.get('meta', {}).get('options', []))
                await self.send(chat, text)
            if approval and approval['status'] == 'pending':
                # Params are complete. Never let truncation hide the action the user is approving.
                text = self.redact(f"Approval #{approval['id']}\n{approval['connector']}.{approval['method']}\n"
                                   f"{approval['target']}\n{approval['purpose']}\n{approval['reason']}\n"
                                   + json.dumps(approval['params'], ensure_ascii=False, indent=2))
                if len(text) > 1800:
                    await self.send(chat, 'Approval details are long; please approve in the desktop app.')
                    continue
                keyboard = [[{'text': SCOPE_LABELS.get(scope, 'Deny'),
                              'callback_data': self.button(approval, scope, chat, row['user'])}]
                            for scope in [*approval['options'], 'deny'] if scope in SCOPES]
                await self.send(chat, text, keyboard)

    async def poll_once(self):
        updates = await self.api('getUpdates', offset=self.offset, timeout=25,
                                 allowed_updates=['message', 'callback_query'])
        for update in updates:
            if update['update_id'] < self.offset:
                continue
            await self.handle(update)
            self.offset = update['update_id'] + 1
            self.store.data['offset'] = self.offset
            self.store.save()

    async def poll(self):
        while True:
            try:
                await self.poll_once()
            except (httpx.HTTPError, RuntimeError, ValueError, KeyError, TypeError):
                self.db.log('channel_error', 'Telegram polling failed; retrying')
                await asyncio.sleep(3)

    async def outgoing(self):
        while True:
            event = await self.queue.get()
            try:
                await self.forward(event)
            except (httpx.HTTPError, RuntimeError, ValueError, KeyError, TypeError):
                self.db.log('channel_error', 'Telegram delivery failed; review the desktop conversation')

    def start(self):
        self.queue = self.bus.subscribe()
        self.tasks = [asyncio.create_task(self.poll()), asyncio.create_task(self.outgoing())]

    async def stop(self):
        for t in self.tasks:
            t.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        if self.queue is not None:
            self.bus.unsubscribe(self.queue)
        await self.client.aclose()
        unprotect_logs(self.log_filter)
