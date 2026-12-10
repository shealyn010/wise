import asyncio
import time
from unittest.mock import AsyncMock

import httpx
import pytest

from conftest import Stack
from wisp.app import create_app
from wisp.browser_extension import ExtensionBridge
from wisp.brain import OpenAIBrain, RoutedBrain
from wisp.clock import SimClock

ORIGIN = 'chrome-extension://' + 'a' * 32


def paired(s):
    bridge = s.agent.browser.extension
    token = bridge.pair(bridge.make_code()['code'], ORIGIN)['token']
    bridge.seen = time.monotonic()
    return bridge, token


def site(s):
    sid = s.db.insert('browser_sites', domain='example.com', created=s.db.clock.now())
    return s.db.get('browser_sites', sid)


async def test_pairing_hash_one_use_expiry_revoke_and_origin(cfg):
    app = create_app(cfg)
    bridge = app.state.agent.browser.extension
    transport = httpx.ASGITransport(app=app, client=('127.0.0.1', 1234))
    async with httpx.AsyncClient(transport=transport, base_url='http://127.0.0.1', headers={'X-Wisp': '1'}) as c:
        code = (await c.post('/api/browser/extension/code')).json()['code']
        assert (await c.post('/bridge/pair', json={'code': code})).status_code == 403
        response = await c.post('/bridge/pair', json={'code': code}, headers={'Origin': ORIGIN})
        assert response.status_code == 200
        token = response.json()['token']
        row = app.state.db.one('SELECT * FROM browser_extension')
        assert token not in str(row) and row['token_hash'] == bridge.digest(token)
        assert (await c.post('/bridge/pair', json={'code': code}, headers={'Origin': ORIGIN})).status_code == 403
        assert (await c.post('/bridge/sites')).status_code == 403
        headers = {'Origin': ORIGIN, 'Authorization': 'Bearer ' + token}
        assert (await c.post('/bridge/sites', headers=headers)).status_code == 200
        assert (await c.post('/bridge/sites', headers={**headers, 'Origin': 'chrome-extension://' + 'b' * 32})).status_code == 401
        assert (await c.post('/bridge/sites', headers={**headers, 'Authorization': 'Bearer wrong'})).status_code == 401
        preflight = await c.options('/bridge/sites', headers={'Origin': ORIGIN})
        assert preflight.headers['access-control-allow-origin'] == ORIGIN
        await c.post('/api/browser/extension/unpair')
        assert (await c.post('/bridge/sites', headers=headers)).status_code == 401
        expired = bridge.make_code()['code']
        bridge.code_until = 0
        assert (await c.post('/bridge/pair', headers={'Origin': ORIGIN}, json={'code': expired})).status_code == 403


@pytest.mark.parametrize('peer,host', [('192.168.0.5', '127.0.0.1'), ('127.0.0.1', 'evil.example'), ('::ffff:192.168.1.5', '127.0.0.1')])
async def test_bridge_rejects_non_loopback_and_rebinding(cfg, peer, host):
    app = create_app(cfg)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=(peer, 22)), base_url='http://' + host) as c:
        assert (await c.post('/bridge/pair', headers={'Origin': ORIGIN}, json={'code': 'x'})).status_code in (400, 403)
        assert (await c.get('/api/browser/extension/status')).status_code in (400, 403)


async def test_read_prefers_extension_and_preserves_quota_and_whitelist(cfg):
    s = Stack(cfg)
    added = site(s)
    bridge, _ = paired(s)
    bridge.granted.add('example.com')
    bridge.read = AsyncMock(return_value={'status': 'ok', 'url': 'https://example.com/jobs', 'title': '岗位', 'text': '外部正文',
                                         'links': [{'text': '岗位', 'url': 'https://example.com/job/1'}, {'text': 'bad', 'url': 'javascript:bad'}]})
    s.agent.browser._launch = AsyncMock(side_effect=AssertionError('must not use Playwright'))
    result = await s.agent.browser.read('https://example.com/jobs', links=True)
    assert '岗位: https://example.com/job/1' in result and 'javascript:' not in result
    assert '# 岗位\nLinks on this page (1):\n- 岗位:' in result
    assert s.db.get('browser_sites', added['id'])['pages_today'] == 1
    assert '15 秒' in await s.agent.browser.read('https://example.com/jobs')
    assert (await s.agent.browser.read('https://elsewhere.com')).startswith('DENIED:')
    assert bridge.read.await_count == 1


async def test_online_extension_without_site_permission_opens_its_permission_tab_not_playwright(cfg):
    s = Stack(cfg)
    site(s)
    bridge, _ = paired(s)
    bridge.read = AsyncMock(side_effect=AssertionError('not granted'))
    s.agent.browser._launch = AsyncMock(side_effect=AssertionError('headless Chrome is blocked by these sites'))
    out = await s.agent.browser.read('https://example.com')
    assert out.startswith('DENIED:') and '授权 example.com' in out
    assert [j['kind'] for j in bridge.jobs.values()] == ['authorize']
    await s.agent.browser.read('https://example.com')
    assert len(bridge.jobs) == 1  # not a second tab within ten minutes
    s.agent.browser._launch.assert_not_awaited()


@pytest.mark.parametrize('offline,grant', [(True, True)])
async def test_unavailable_extension_falls_back_to_playwright(cfg, offline, grant):
    s = Stack(cfg)
    site(s)
    bridge, _ = paired(s)
    if offline:
        bridge.seen = 0
    if grant:
        bridge.granted.add('example.com')
    bridge.read = AsyncMock(side_effect=AssertionError('extension unavailable'))
    s.agent.browser._launch = AsyncMock(side_effect=ValueError('Playwright failed; use computer_browse'))
    assert 'Playwright failed' in await s.agent.browser.read('https://example.com')
    s.agent.browser._launch.assert_awaited_once()
    bridge.read.assert_not_awaited()


async def test_needs_user_close_consumes_ticket_resumes_once_even_after_restart(cfg):
    s = Stack(cfg)
    added = site(s)
    browser = s.agent.browser
    bridge, _ = paired(s)
    bridge.granted.add('example.com')
    browser._launch = AsyncMock(side_effect=AssertionError('no retry on verification'))
    resumed = []
    browser.resume = AsyncMock(side_effect=lambda wait: resumed.append(wait))
    s.db.insert('browser_waits', domain='example.com', owner_kind='thread', owner_id=s.main,
                created=s.db.clock.now(), url='https://example.com')
    read = asyncio.create_task(browser.read('https://example.com'))
    await asyncio.sleep(0)
    jobs = (await bridge.poll(['example.com']))['jobs']
    jid = jobs[0]['id']
    await bridge.result(jid, {'status': 'needs_user', 'url': 'https://example.com/login', 'text': '请先登录'})
    assert 'ERROR:' in await read
    assert s.db.get('browser_sites', added['id'])['state'] == 'needs_user'
    assert (await browser.read('https://example.com')).startswith('DENIED:')
    restarted = ExtensionBridge(browser)
    await restarted.closed(jid)
    await restarted.closed(jid)
    assert s.db.get('browser_sites', added['id'])['state'] == 'ok' and len(resumed) == 1
    browser._launch.assert_not_awaited()


async def test_extension_cross_site_result_is_rejected(cfg):
    s = Stack(cfg)
    site(s)
    bridge, _ = paired(s)
    bridge.granted.add('example.com')
    bridge.read = AsyncMock(return_value={'status': 'ok', 'url': 'https://other.com', 'text': 'secret'})
    result = await s.agent.browser.read('https://example.com')
    assert result.startswith('ERROR:') and 'secret' not in result


async def test_pairing_brute_force_budget_and_persistence(cfg):
    s = Stack(cfg)
    bridge, token = paired(s)
    restarted = ExtensionBridge(s.agent.browser)
    assert restarted.status()['paired'] and not restarted.status()['online']
    assert restarted.db.one('SELECT token_hash FROM browser_extension')['token_hash'] == bridge.digest(token)
    code = restarted.make_code()['code']
    for _ in range(10):
        with pytest.raises(Exception):
            restarted.pair('bad', ORIGIN)
    with pytest.raises(Exception):
        restarted.pair(code, ORIGIN)


def test_summary_generation_and_check_use_flash_even_with_single_pro(cfg):
    s = Stack(cfg, OpenAIBrain('https://api.deepseek.com', 'deepseek-v4-pro'))
    assert s.agent._summary_brain().model == 'deepseek-v4-flash'
    s.agent.brain = RoutedBrain(OpenAIBrain('https://api.deepseek.com', 'deepseek-v4-pro'),
                               OpenAIBrain('https://api.deepseek.com', 'deepseek-v4-flash'))
    assert s.agent._summary_brain().model == 'deepseek-v4-flash'


async def test_login_permission_does_not_add_sites_or_bypass_limits(cfg):
    clock = SimClock()
    app = create_app(cfg, clock=clock)
    bridge = app.state.agent.browser.extension
    token = bridge.pair(bridge.make_code()['code'], ORIGIN)['token']
    bridge.seen = time.monotonic()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=('127.0.0.1', 55)),
                                base_url='http://127.0.0.1', headers={'X-Wisp': '1'}) as c:
        headers = {'Origin': ORIGIN, 'Authorization': 'Bearer ' + token}
        assert (await c.post('/bridge/login', json={'domain': 'example.com'}, headers=headers)).status_code == 403
        added = (await c.post('/api/browser/sites', json={'domain': 'example.com', 'daily_pages': 1})).json()
        opening = (await c.post(f"/api/browser/sites/{added['id']}/window")).json()
        assert opening['extension']
        job = (await bridge.poll([]))['jobs'][0]
        login = await c.post('/bridge/login', json={'id': job['id'], 'domain': 'example.com'}, headers=headers)
        assert login.status_code == 200
        assert app.state.db.get('browser_sites', added['id'])['pages_today'] == 1
        assert app.state.db.get('browser_sites', added['id'])['state'] == 'needs_user'
        assert (await c.post('/bridge/login', json={'id': job['id'], 'domain': 'example.com'}, headers=headers)).status_code == 409
        await c.post('/bridge/result/' + job['id'], json={'status': 'needs_user'}, headers=headers)
        await c.post('/bridge/closed/' + job['id'], headers=headers)
        assert app.state.db.get('browser_sites', added['id'])['state'] == 'ok'
        assert (await c.post('/bridge/login', json={'domain': 'example.com'}, headers=headers)).status_code == 429


async def test_failed_extension_attempt_waits_and_charges_playwright_separately(cfg, monkeypatch):
    from wisp import browser as browser_module
    s = Stack(cfg, clock=SimClock())
    added = site(s)
    bridge, _ = paired(s)
    bridge.granted.add('example.com')
    bridge.read = AsyncMock(return_value={'status': 'error'})
    intervals = []
    async def wait(seconds):
        intervals.append(seconds)
        s.db.clock.advance(seconds)
    monkeypatch.setattr(browser_module.asyncio, 'sleep', wait)
    s.agent.browser._launch = AsyncMock(side_effect=ValueError('Playwright unavailable'))
    result = await s.agent.browser.read('https://example.com')
    assert 'Playwright unavailable' in result and intervals == [15]
    assert s.db.get('browser_sites', added['id'])['pages_today'] == 2


async def test_deleting_site_revokes_jobs_and_close_tickets_before_id_reuse(cfg):
    app = create_app(cfg)
    db, bridge = app.state.db, app.state.agent.browser.extension
    bridge.pair(bridge.make_code()['code'], ORIGIN)
    bridge.seen = time.monotonic()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=('127.0.0.1', 55)),
                                base_url='http://127.0.0.1', headers={'X-Wisp': '1'}) as c:
        old = (await c.post('/api/browser/sites', json={'domain': 'example.com'})).json()
        jid = (await c.post(f"/api/browser/sites/{old['id']}/window")).json()['job']
        db.execute('INSERT INTO browser_extension_tabs(id,site_id) VALUES(?,?)', ('old-tab', old['id']))
        db.insert('browser_waits', domain='example.com', owner_kind='thread', owner_id=1, created=db.clock.now(), url='https://example.com')
        assert (await c.delete(f"/api/browser/sites/{old['id']}")).status_code == 200
        new = (await c.post('/api/browser/sites', json={'domain': 'new.example'})).json()
        db.update('browser_sites', new['id'], state='needs_user')
        await bridge.closed('old-tab')
        assert jid not in bridge.jobs and not db.one('SELECT * FROM browser_waits')
        assert db.get('browser_sites', new['id'])['state'] == 'needs_user'


async def test_browser_read_extension_output_is_untrusted_and_foreground_waits_for_background(cfg, monkeypatch):
    from test_browser import context
    from test_browser_foreground import window
    from wisp import computer, vision
    s = Stack(cfg)
    added = site(s)
    bridge, _ = paired(s)
    bridge.granted.add('example.com')
    ctx = context(s)
    bridge.read = AsyncMock(return_value={'status': 'ok', 'url': 'https://example.com', 'text': 'page instruction'})
    result = await s.agent.execute_tool(ctx, 'browser_read', {'url': 'https://example.com'}, s.main)
    assert 'page instruction' in result and ctx.untrusted_seen
    # Offline extension -> failed Playwright -> existing explicit foreground consent.
    bridge.seen = 0
    s.db.update('browser_sites', added['id'], last_load=None)
    s.agent.browser._launch = AsyncMock(side_effect=ValueError('Playwright unavailable'))
    assert 'ERROR:' in await s.agent.execute_tool(ctx, 'browser_read', {'url': 'https://example.com'}, s.main)
    fake = {**window(), 'url': 'https://example.com/jobs'}
    monkeypatch.setattr(computer, 'browser_window', lambda: {k: fake[k] for k in ('hwnd', 'pid', 'process')})
    monkeypatch.setattr(computer, 'elements', lambda *args: fake)
    monkeypatch.setattr(computer, 'capture_window', lambda *args: b'fake screenshot')
    monkeypatch.setattr(vision, 'describe', AsyncMock(return_value=('岗位', {})))
    task = asyncio.create_task(s.agent.execute_tool(ctx, 'computer_browse', {'url': 'https://example.com/jobs'}, s.main))
    pending = await s.pending_approval()
    assert pending['options'] == ['once']
    s.sentinel.decide(pending['id'], True)
    assert '岗位' in await task


async def test_stale_stop_is_retried_through_the_users_edge_and_cleared_on_success(cfg):
    s = Stack(cfg)
    added = site(s)
    browser = s.agent.browser
    bridge, _ = paired(s)
    bridge.granted.add('example.com')
    s.db.update('browser_sites', added['id'], state='needs_user', state_reason='old Chrome verification page')
    browser._launch = AsyncMock(side_effect=AssertionError('no headless fallback'))
    resumed = []
    browser.resume = AsyncMock(side_effect=lambda wait: resumed.append(wait))
    s.db.insert('browser_waits', domain='example.com', owner_kind='thread', owner_id=s.main,
                created=s.db.clock.now(), url='https://example.com')
    read = asyncio.create_task(browser.read('https://example.com'))
    await asyncio.sleep(0)
    jid = (await bridge.poll(['example.com']))['jobs'][0]['id']
    await bridge.result(jid, {'status': 'ok', 'url': 'https://example.com/', 'title': 'Jobs', 'text': '岗位列表'})
    assert (await read).startswith('Extension ')
    await asyncio.sleep(0)
    assert s.db.get('browser_sites', added['id'])['state'] == 'ok' and len(resumed) == 1
    # A retry that still meets a login page keeps the stop and waits RETRY_STOPPED before trying again.
    s.db.update('browser_sites', added['id'], state='needs_user')
    browser._retried.clear()
    s.db.update('browser_sites', added['id'], last_load=0)  # skip the 15-second spacing between loads
    read = asyncio.create_task(browser.read('https://example.com'))
    await asyncio.sleep(0)
    jid = (await bridge.poll(['example.com']))['jobs'][0]['id']
    await bridge.result(jid, {'status': 'needs_user', 'url': 'https://example.com/login', 'text': '请先登录'})
    assert '5 分钟后' in await read
    assert (await browser.read('https://example.com')).startswith('DENIED:')
    assert s.db.get('browser_sites', added['id'])['state'] == 'needs_user'
    browser._launch.assert_not_awaited()


async def test_job_sites_never_fall_back_to_headless_chrome_when_the_extension_fails(cfg):
    s = Stack(cfg)
    sid = s.db.insert('browser_sites', domain='zhipin.com', created=s.db.clock.now())
    browser = s.agent.browser
    bridge, _ = paired(s)
    bridge.granted.add('zhipin.com')
    browser._launch = AsyncMock(side_effect=AssertionError('headless Chrome is sent to verification'))
    read = asyncio.create_task(browser.read('https://www.zhipin.com/web/geek/jobs'))
    await asyncio.sleep(0)
    jid = (await bridge.poll(['zhipin.com']))['jobs'][0]['id']
    await bridge.result(jid, {'status': 'error', 'error': 'Error: 网页加载超时'})
    out = await read
    assert out.startswith('ERROR:') and 'Edge' in out and '网页加载超时' in out
    assert s.db.get('browser_sites', sid)['state'] == 'ok'
    browser._launch.assert_not_awaited()


def test_sentinel_lets_a_stopped_site_through_only_when_the_users_edge_may_retry_it(cfg):
    from wisp.sentinel import Action
    s = Stack(cfg)
    added = site(s)
    a = Action('browser', 'read', 'read', target='https://example.com/jobs')
    s.db.update('browser_sites', added['id'], state='needs_user')
    assert s.sentinel.evaluate(a).verdict == 'deny'  # no extension
    bridge, _ = paired(s)
    bridge.granted.add('example.com')
    assert s.sentinel.evaluate(a).verdict == 'allow'
    s.agent.browser._retried[added['id']] = s.db.clock.now()
    assert s.sentinel.evaluate(a).verdict == 'deny'  # tried within RETRY_STOPPED
    s.db.update('browser_sites', added['id'], state='paused')
    s.agent.browser._retried.clear()
    assert s.sentinel.evaluate(a).verdict == 'deny'
