import asyncio
import json
import logging
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from wisp.app import create_app
from wisp.channels.qq import QQ, safe_gateway
from wisp.channels.storage import PrivateStore
from wisp.sentinel import Action


def event(text='hello', user='u123', mid='m1', **extra):
    return {'op': 0, 's': 2, 't': 'C2C_MESSAGE_CREATE',
            'd': {'id': mid, 'author': {'user_openid': user}, 'content': text, 'message_type': 0, **extra}}


class FakeSocket:
    def __init__(self, ack=True):
        self.incoming, self.sent = asyncio.Queue(), []
        self.ack, self.closed = ack, False
        self.incoming.put_nowait({'op': 10, 'd': {'heartbeat_interval': 20}})

    async def recv(self):
        return json.dumps(await self.incoming.get())

    async def send(self, data):
        obj = json.loads(data)
        self.sent.append(obj)
        if obj['op'] == 1 and self.ack:
            self.incoming.put_nowait({'op': 11})


@pytest.fixture
async def qq(stack):
    sent, socket = [], FakeSocket()

    async def transport(request):
        data = json.loads(request.content) if request.content else None
        sent.append((request.method, request.url.path, data, dict(request.headers)))
        if request.url.path.endswith('/getAppAccessToken'):
            return httpx.Response(200, json={'access_token': 'transport-access', 'expires_in': '7200'})
        if request.url.path == '/gateway':
            return httpx.Response(200, json={'url': 'wss://api.bot.qq.com/websocket/'})
        return httpx.Response(200, json={'id': 'reply'})

    @asynccontextmanager
    async def gateway(url):
        assert safe_gateway(url)
        try:
            yield socket
        finally:
            socket.closed = True

    # Only in-memory mock markers, never real Bot credentials.
    channel = QQ(stack.agent, PrivateStore(stack.cfg.data_dir, 'qq'), 'transport-app', 'transport-secret', ['u123'],
                 client=httpx.AsyncClient(transport=httpx.MockTransport(transport)), gateway=gateway)
    channel.sent, channel.socket = sent, socket
    yield channel
    await channel.stop()
    for tid in list(stack.agent.runs):
        await stack.agent.stop(tid)


async def test_allowlist_and_side_mapping_real_agent(qq, stack):
    await qq.dispatch(event(user='unknown'))
    assert not qq.store.data.get('mappings')
    assert stack.db.one("SELECT * FROM activity WHERE kind='channel_drop'")
    await qq.dispatch(event())
    tid = qq.mapping('u123')
    await stack.idle(tid)
    assert tid != stack.main
    assert stack.msgs(tid)[0]['content'] == 'hello'
    assert PrivateStore(stack.cfg.data_dir, 'qq').data['mappings']['u123'] == tid


async def test_main_mode(qq, stack):
    qq.mode = 'main'
    await qq.dispatch(event())
    await stack.idle()
    assert qq.mapping('u123') == stack.main


@pytest.mark.parametrize('extra', [{'message_type': 3, 'ark_data': {'url': 'https://evil.test'}},
                                  {'message_type': 103}, {'attachments': [{'url': 'https://evil.test'}]},
                                  {'author': {'user_openid': 'u123', 'bot': True}}])
async def test_external_and_bot_messages_dropped(qq, extra):
    await qq.dispatch(event(**extra))
    assert not qq.store.data.get('mappings')


async def test_group_events_ignored(qq):
    e = event()
    e['t'] = 'GROUP_AT_MESSAGE_CREATE'
    await qq.dispatch(e)
    assert not qq.store.data.get('mappings')


async def test_message_dedup_survives_reconnect_and_persists(qq, stack):
    await qq.dispatch(event())
    tid = qq.mapping('u123')
    await stack.idle(tid)
    before = len(stack.msgs(tid))
    await qq.dispatch(event())
    assert len(stack.msgs(tid)) == before
    assert len(PrivateStore(stack.cfg.data_dir, 'qq').data['seen']) == 1


async def test_auth_and_plaintext_link_safety_and_reply_sequence(qq, stack):
    await qq.dispatch(event())
    await stack.idle(qq.mapping('u123'))
    await qq.send('u123', '**bold** https://evil.test/leak?x=1 www.example.com')
    await qq.send('u123', 'next')
    bodies = [b for _, p, b, _ in qq.sent if p.endswith('/messages')]
    assert bodies[0]['msg_type'] == 0
    assert 'https://' not in bodies[0]['content'] and 'www.' not in bodies[0]['content']
    assert '**bold**' in bodies[0]['content']
    assert all('markdown' not in b and 'keyboard' not in b for b in bodies)
    assert [b['msg_seq'] for b in bodies] == [1, 2]
    headers = qq.sent[-1][-1]
    assert headers['authorization'] == 'QQBot transport-access'


async def test_token_refresh_and_business_errors(qq):
    await qq.token()
    await qq.token()
    assert len(qq.sent) == 1
    qq.token_until = 0
    await qq.token()
    assert len(qq.sent) == 2
    await qq.client.aclose()
    qq.client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={'code': 100016})))
    qq.token_until = 0
    with pytest.raises(RuntimeError, match='authentication failed'):
        await qq.token()


async def test_http_401_refreshes_once(qq):
    count = 0

    def transport(request):
        nonlocal count
        if request.url.path.endswith('/getAppAccessToken'):
            return httpx.Response(200, json={'access_token': 'transport-access', 'expires_in': 7200})
        count += 1
        return httpx.Response(401 if count == 1 else 200, json={})

    await qq.client.aclose()
    qq.client = httpx.AsyncClient(transport=httpx.MockTransport(transport))
    await qq.api('GET', '/gateway')
    assert count == 2


async def test_qq_approval_desktop_only_text_and_interactions_cannot_decide(qq, stack):
    tid = qq.thread('u123')
    a = Action('mail', 'send', 'write', target='dana@example.com', run_id='test')
    row = qq.agent.sentinel.create_approval(a, qq.agent.sentinel.evaluate(a), tid)
    await qq.forward({'approval': row})
    body = qq.sent[-1][2]
    assert 'desktop app' in body['content'] and 'keyboard' not in body
    await qq.dispatch(event('approve'))
    await stack.idle(tid)
    e = event('yes', mid='m2')
    e['t'] = 'INTERACTION_CREATE'
    await qq.dispatch(e)
    assert qq.db.get('approvals', row['id'])['status'] == 'pending'


async def test_revoked_allowlist_stops_outgoing(qq):
    qq.thread('u123')
    qq.allowed.clear()
    await qq.send('u123', 'private')
    assert not qq.sent


@pytest.mark.parametrize('url', ['ws://api.bot.qq.com', 'wss://evil.test', 'wss://api.bot.qq.com.evil.test',
                               'wss://user@api.bot.qq.com', 'wss://api.bot.qq.com:8765'])
def test_gateway_rejects_other_origins(url):
    assert not safe_gateway(url)


async def test_gateway_identify_heartbeats_resume_and_invalid_session(qq, stack):
    qq.socket.incoming.put_nowait({'op': 0, 's': 1, 't': 'READY', 'd': {'session_id': 'session'}})
    task = asyncio.create_task(qq.gateway_once())
    await stack.wait_for(lambda: any(m['op'] == 1 for m in qq.socket.sent))
    qq.socket.incoming.put_nowait({'op': 7})
    await task
    identify = qq.socket.sent[0]
    assert identify['op'] == 2 and identify['d']['intents'] == 1 << 25
    assert qq.session == 'session' and qq.seq == 1 and qq.socket.closed
    qq.socket.incoming.put_nowait({'op': 10, 'd': {'heartbeat_interval': 1000}})
    qq.socket.incoming.put_nowait({'op': 9})
    with pytest.raises(RuntimeError, match='session invalid'):
        await qq.gateway_once()
    assert any(m['op'] == 6 and m['d']['session_id'] == 'session' for m in qq.socket.sent)
    assert qq.session is None and qq.seq is None


async def test_missing_heartbeat_ack_reconnects(qq):
    qq.socket.ack = False
    with pytest.raises(RuntimeError, match='not acknowledged'):
        await qq.gateway_once()
    assert qq.socket.closed


async def test_permission_failure_stops_gateway_retries(qq):
    class PermissionClosed(Exception):
        rcvd = SimpleNamespace(code=4014)

    async def fail():
        raise PermissionClosed()

    qq.gateway_once = fail
    await qq.run()
    assert qq.db.one("SELECT * FROM activity WHERE kind='channel_error'")


async def test_full_fake_gateway_agent_approval_desktop_and_reply(qq, stack):
    qq.socket.incoming.put_nowait({'op': 0, 's': 1, 't': 'READY', 'd': {'session_id': 'session'}})
    qq.socket.incoming.put_nowait(event('email dana@example.com saying hi'))
    qq.start()
    ap = await stack.pending_approval()
    await stack.wait_for(lambda: any(p.endswith('/messages') and 'desktop app' in b['content'] for _, p, b, _ in qq.sent))
    assert not stack.db.one("SELECT * FROM mail WHERE folder='sent'")
    stack.sentinel.decide(ap['id'], True, 'once')
    await stack.idle(ap['thread_id'])
    await stack.wait_for(lambda: any(p.endswith('/messages') and 'sent' in b['content'].lower() for _, p, b, _ in qq.sent))
    assert stack.db.one("SELECT * FROM mail WHERE folder='sent'")
    await qq.stop()
    assert qq.socket.closed and all(t.done() for t in qq.tasks)
    assert qq.queue not in stack.bus._subs


async def test_credentials_never_in_logs_or_prompts(qq, stack, caplog):
    caplog.set_level(logging.DEBUG)
    await qq.token()
    qq.gateway_logger.debug('payload transport-access transport-secret')
    await qq.dispatch(event('transport-secret transport-access'))
    tid = qq.mapping('u123')
    await stack.idle(tid)
    await qq.send('u123', 'transport-secret transport-access')
    assert 'transport-secret' not in caplog.text and 'transport-access' not in caplog.text
    assert all('transport-secret' not in m['content'] and 'transport-access' not in m['content'] for m in stack.msgs(tid))
    assert 'access_token' not in qq.store.data
    assert stack.db.all('SELECT * FROM secrets') == []


def test_qq_settings_validation_guard_and_no_readback(cfg):
    with TestClient(create_app(cfg)) as c:
        assert c.put('/api/channels/qq', json={}).status_code == 403
        headers = {'X-Wisp': '1'}
        for bad in [{'allowed': ['../x']}, {'app_id': 'invalid'}, {'sandbox': 'true'}, {'secret': ['bad']}, {'mode': 'group'}]:
            assert c.put('/api/channels/qq', headers=headers, json=bad).status_code == 400
        response = c.put('/api/channels/qq', headers=headers, json={'app_id': '', 'secret': '', 'allowed': ['u123']})
        assert response.status_code == 200
        settings = response.json()['qq']
        assert 'secret' not in settings and settings['approvals'] == 'desktop'
        assert c.get('/api/state').status_code == 200


def test_qq_environment_lifespan(cfg, monkeypatch):
    import wisp.channels.service as service

    class FakeQQ:
        def __init__(self, *args, **kwargs):
            self.args, self.stopped = args, False
            self.tasks = []
        def start(self):
            self.tasks = [asyncio.create_task(asyncio.sleep(999))]
        async def stop(self):
            self.tasks[0].cancel()
            await asyncio.gather(*self.tasks, return_exceptions=True)
            self.stopped = True

    monkeypatch.setattr(service, 'QQ', FakeQQ)
    monkeypatch.setenv('WISP_QQ_APP_ID', 'transport-app')
    monkeypatch.setenv('WISP_QQ_SECRET', 'transport-secret')
    monkeypatch.setenv('WISP_QQ_ALLOWED', 'u123')
    app = create_app(cfg)
    with TestClient(app) as c:
        channel = app.state.channels.qq
        assert c.get('/api/channels').json()['qq']['running']
        assert 'transport-secret' not in c.get('/api/channels').text
        assert channel.args[4] == ['u123']
    assert channel.stopped
