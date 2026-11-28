import asyncio
import json
import logging
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from wisp.app import create_app
from wisp.channels.storage import PrivateStore
from wisp.channels.telegram import Telegram
from wisp.sentinel import Action


def incoming(text='hello', user=123, **extra):
    return {'message': {'from': {'id': user}, 'chat': {'id': user, 'type': 'private'}, 'text': text, **extra}}


@pytest.fixture
async def tg(stack):
    sent, updates = [], []

    async def transport(request):
        body = json.loads(request.content)
        sent.append((request.url.path.rsplit('/', 1)[-1], body))
        if request.url.path.endswith('/getUpdates'):
            await asyncio.sleep(.01)
            result, updates[:] = list(updates), []
        else:
            result = {'message_id': len(sent)}
        return httpx.Response(200, json={'ok': True, 'result': result})

    # Transport-only credential marker; never a real or syntactically valid Bot token.
    channel = Telegram(stack.agent, PrivateStore(stack.cfg.data_dir, 'telegram'), 'mock-only', ['123'],
                       client=httpx.AsyncClient(transport=httpx.MockTransport(transport)))
    channel.sent, channel.updates = sent, updates
    yield channel
    await channel.stop()
    for tid in list(stack.agent.runs):
        await stack.agent.stop(tid)


def approval(tg, *, scope='once'):
    tid = tg.thread('123', '123')
    action = Action('mail', 'send', 'write', target='dana@example.com', run_id='test', params={'body': 'Hi'})
    row = tg.sentinel.create_approval(action, tg.sentinel.evaluate(action), tid)
    data = tg.button(row, scope, '123', '123')
    return row, {'id': 'cb', 'from': {'id': 123}, 'message': {'chat': {'id': 123, 'type': 'private'}}, 'data': data}


async def test_allowlist_drops_unknown_without_thread_or_prompt(tg, stack):
    await tg.handle(incoming(user=999))
    assert stack.msgs() == []
    assert not tg.store.data.get('mappings')
    assert stack.db.one("SELECT * FROM activity WHERE kind='channel_drop'")


@pytest.mark.parametrize('extra', [{'chat': {'id': -1, 'type': 'group'}}, {'forward_origin': {}},
                                  {'sender_chat': {}}, {'from': {'id': 123, 'is_bot': True}}])
async def test_non_private_or_forwarded_messages_are_dropped(tg, extra):
    await tg.handle(incoming(**extra))
    assert not tg.store.data.get('mappings')


async def test_side_mapping_persists_and_calls_real_agent(tg, stack):
    await tg.handle(incoming('hello Wisp'))
    tid = tg.mapping('123')['thread']
    await stack.idle(tid)
    assert tid != stack.main
    assert stack.db.get('threads', tid)['title'] == 'Telegram · 123'
    assert stack.msgs(tid)[0]['content'] == 'hello Wisp'
    assert PrivateStore(stack.cfg.data_dir, 'telegram').data['mappings']['123']['thread'] == tid
    assert tg.thread('123', '123') == tid


async def test_main_mode_is_explicit(tg, stack):
    tg.mode = 'main'
    await tg.handle(incoming())
    await stack.idle()
    assert tg.mapping('123')['thread'] == stack.main


async def test_plain_text_previews_off_chunking_and_options(tg):
    tid = tg.thread('123', '123')
    await tg.forward({'message': {'thread_id': tid, 'role': 'agent', 'kind': 'options',
                                 'content': '<b>https://evil.example/private</b>', 'meta': {'options': ['one', 'two']}}})
    await tg.send('123', '😀' * 4000)
    bodies = [b for method, b in tg.sent if method == 'sendMessage']
    assert bodies[0]['text'].endswith('one\ntwo')
    assert '<b>' in bodies[0]['text']
    assert len(bodies) == 4
    for body in bodies:
        assert 'parse_mode' not in body and body['disable_web_page_preview'] is True
        assert body['link_preview_options'] == {'is_disabled': True}
        assert len(body['text'].encode('utf-16-le')) <= 8192


async def test_signed_callback_valid_single_use(tg):
    row, cb = approval(tg)
    assert len(cb['data'].encode()) <= 64
    assert tg.callback(cb)
    assert tg.db.get('approvals', row['id'])['status'] == 'allowed'
    assert not tg.callback(cb)


@pytest.mark.parametrize('tamper', ['mac', 'user', 'chat', 'scope', 'expired', 'decided', 'mapping', 'unoffered', 'malformed'])
async def test_invalid_callbacks_cannot_decide(tg, tamper):
    row, cb = approval(tg)
    if tamper == 'mac':
        cb['data'] = cb['data'][:-1] + ('0' if cb['data'][-1] != '0' else '1')
    elif tamper == 'user':
        cb['from']['id'] = 456
        tg.allowed.add('456')
    elif tamper == 'chat':
        cb['message']['chat']['id'] = -123
    elif tamper == 'scope':
        cb['data'] = cb['data'].replace('.0.', '.5.', 1)
    elif tamper == 'expired':
        nonce = cb['data'].split('.')[2]
        tg.nonces[nonce] = (*tg.nonces[nonce][:-1], time.monotonic() - 1)
    elif tamper == 'decided':
        tg.sentinel.decide(row['id'], False)
    elif tamper == 'mapping':
        tg.store.data['mappings']['123']['thread'] = tg.db.main_thread_id
    elif tamper == 'unoffered':
        tg.db.update('approvals', row['id'], options=['hour'])
    else:
        cb['data'] = 'nonsense'
    assert not tg.callback(cb)
    assert tg.db.get('approvals', row['id'])['status'] == ('denied' if tamper == 'decided' else 'pending')


async def test_deny_callback(tg):
    row, cb = approval(tg, scope='deny')
    assert tg.callback(cb)
    assert tg.db.get('approvals', row['id'])['status'] == 'denied'


async def test_deleted_approval_id_reuse_does_not_authorize_new_action(tg):
    row, old_callback = approval(tg)
    tg.db.execute('DELETE FROM approvals WHERE id=?', (row['id'],))
    action = Action('mail', 'send', 'write', target='different@example.com', run_id='replacement', params={'body': 'different'})
    replacement = tg.sentinel.create_approval(action, tg.sentinel.evaluate(action), row['thread_id'])
    assert replacement['id'] == row['id']
    assert not tg.callback(old_callback)
    assert tg.db.get('approvals', replacement['id'])['status'] == 'pending'


async def test_typed_approve_never_decides(tg, stack):
    row, _ = approval(tg)
    await tg.handle(incoming('approve'))
    await stack.idle(row['thread_id'])
    assert tg.db.get('approvals', row['id'])['status'] == 'pending'


async def test_pairing_once_expiration_attempt_limit(tg):
    code = tg.pair_code()
    await tg.handle(incoming('/pair ' + code, user=456))
    assert '456' in tg.allowed and tg.pairing is None
    await tg.handle(incoming('/pair ' + code, user=789))
    assert '789' not in tg.allowed
    code = tg.pair_code()
    tg.pairing = (code, time.monotonic() - 1)
    await tg.handle(incoming('/pair ' + code, user=789))
    assert '789' not in tg.allowed
    tg.pair_code()
    for _ in range(10):
        await tg.handle(incoming('/pair wrong', user=789))
    assert tg.pairing is None


async def test_revocation_stops_outgoing_and_callbacks(tg):
    row, cb = approval(tg)
    tg.allowed.clear()
    await tg.forward({'approval': row})
    assert not tg.sent
    assert not tg.callback(cb)


async def test_long_approval_has_no_keyboard(tg):
    row, _ = approval(tg)
    row['params'] = {'body': 'x' * 3000}
    await tg.forward({'approval': row})
    body = tg.sent[-1][1]
    assert 'desktop' in body['text'] and 'reply_markup' not in body


async def test_full_poll_agent_sentinel_button_and_reply(tg, stack):
    tg.updates.append({'update_id': 7, **incoming('email dana@example.com saying hi')})
    tg.start()
    ap = await stack.pending_approval()
    body = await stack.wait_for(lambda: next((b for m, b in tg.sent if m == 'sendMessage' and 'reply_markup' in b), None))
    callback = {'id': 'cb', 'from': {'id': 123}, 'message': {'chat': {'id': 123, 'type': 'private'}},
                'data': body['reply_markup']['inline_keyboard'][0][0]['callback_data']}
    tg.updates.append({'update_id': 8, 'callback_query': callback})
    await stack.wait_for(lambda: tg.db.get('approvals', ap['id'])['status'] == 'allowed')
    await stack.idle(ap['thread_id'])
    await stack.wait_for(lambda: any(m == 'sendMessage' and 'sent' in b['text'].lower() for m, b in tg.sent))
    assert stack.db.one("SELECT * FROM mail WHERE folder='sent'")
    assert tg.offset == 9
    assert any(m == 'answerCallbackQuery' for m, _ in tg.sent)


async def test_token_redacted_from_logs_prompts_and_outputs(tg, stack, caplog):
    caplog.set_level(logging.DEBUG)
    await tg.handle(incoming('token is mock-only'))
    tid = tg.mapping('123')['thread']
    await stack.idle(tid)
    await tg.send('123', 'mock-only')
    assert 'mock-only' not in caplog.text
    assert all('mock-only' not in m['content'] for m in stack.msgs(tid))
    assert tg.sent[-1][1]['text'] == '[channel credential]'
    assert stack.db.all('SELECT * FROM secrets') == []


def test_settings_guards_validation_and_no_token_readback(cfg):
    with TestClient(create_app(cfg)) as c:
        assert c.put('/api/channels/telegram', json={}).status_code == 403
        headers = {'X-Wisp': '1'}
        for bad in [{'allowed': ['-1']}, {'allowed': [123]}, {'mode': 'group'}, {'token': 'not a token'}]:
            assert c.put('/api/channels/telegram', json=bad, headers=headers).status_code == 400
        result = c.put('/api/channels/telegram', json={'token': '', 'allowed': ['123'], 'mode': 'main'}, headers=headers)
        assert result.status_code == 200
        assert result.json()['telegram']['allowed'] == ['123']
        assert 'token' not in result.json()['telegram']
        assert c.post('/api/channels/telegram/pair', headers=headers).status_code == 409


def test_lifespan_and_pairing_settings_use_mock_transport(cfg, monkeypatch):
    import wisp.channels.service as service
    created = []

    async def fake(request):
        await asyncio.sleep(.01)
        return httpx.Response(200, json={'ok': True, 'result': []})

    def factory(*args):
        channel = Telegram(*args, client=httpx.AsyncClient(transport=httpx.MockTransport(fake)))
        created.append(channel)
        return channel

    monkeypatch.setattr(service, 'Telegram', factory)
    monkeypatch.setenv('WISP_TELEGRAM_TOKEN', 'mock-only')
    monkeypatch.delenv('WISP_TELEGRAM_ALLOWED', raising=False)
    app = create_app(cfg)
    with TestClient(app, headers={'X-Wisp': '1'}) as c:
        assert c.get('/api/channels').json()['telegram']['running']
        pair = c.post('/api/channels/telegram/pair').json()
        assert len(pair['code']) == 16 and pair['expires_in'] == 300
        assert 'mock-only' not in c.get('/api/state').text + c.get('/api/channels').text
    assert all(t.done() for t in created[0].tasks)
    assert created[0].queue not in app.state.bus._subs
    assert created[0].client.is_closed
