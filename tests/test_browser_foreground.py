"""Foreground fallback is bounded consent, never a blanket desktop grant. No real desktop access."""
import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from conftest import Stack
from test_browser import add, context
from wisp import computer, tools, vision
from wisp.sentinel import Action


def window():
    return {'hwnd': 42, 'pid': 73, 'process': 'msedge', 'window': 'Jobs - Edge',
            'url': 'https://www.zhipin.com/jobs', 'items': [
                {'id': 1, 'name': '搜索职位', 'type': 'Edit', 'x': 20, 'y': 30},
                {'id': 2, 'name': 'Python 实习', 'type': 'Hyperlink', 'x': 80, 'y': 90,
                 'value': 'https://www.zhipin.com/job_detail/1.html'},
                {'id': 3, 'name': '立即沟通', 'type': 'Button', 'x': 100, 'y': 100}]}


def setup(s, monkeypatch):
    add(s.db, state='needs_user')
    monkeypatch.setattr(computer, 'browser_window', lambda: {k: window()[k] for k in ('hwnd', 'pid', 'process')})
    monkeypatch.setattr(computer, 'elements', lambda *a: window())
    capture = Mock(return_value=b'\x89PNGtest')
    monkeypatch.setattr(computer, 'capture_window', capture)
    monkeypatch.setattr(vision, 'capture_screen', Mock(side_effect=AssertionError('no whole desktop screenshots')))
    monkeypatch.setattr(vision, 'describe', AsyncMock(return_value=('岗位列表', {})))
    return capture


async def approve(s, ctx):
    job = asyncio.create_task(s.agent.execute_tool(ctx, 'computer_browse', {'url': 'https://zhipin.com/jobs'}, s.main))
    for _ in range(100):
        pending = s.db.one("SELECT * FROM approvals WHERE status='pending'")
        if pending:
            return job, pending
        if job.done():
            pytest.fail(await job)
        await asyncio.sleep(.01)
    pytest.fail('no approval')


async def test_once_consent_covers_only_this_window_and_safe_steps(cfg, monkeypatch):
    s = Stack(cfg)
    capture = setup(s, monkeypatch)
    ctx = context(s)
    ctx.untrusted_seen = ctx.tainted = True
    job, pending = await approve(s, ctx)
    capture.assert_not_called()
    assert pending['options'] == ['once'] and pending['params']['hwnd'] == 42
    s.sentinel.decide(pending['id'], True)
    result = await job
    assert '岗位列表' in result and 'Current page URL: https://www.zhipin.com/jobs' in result
    assert 'https://www.zhipin.com/job_detail/1.html' in result
    assert capture.call_args.args == (42, 73)
    scroll, click, search = Mock(), Mock(), Mock()
    monkeypatch.setattr(computer, 'scroll', scroll)
    monkeypatch.setattr(computer, 'click', click)
    monkeypatch.setattr(computer, 'search_input', search)
    for args in ({'action': 'scroll', 'amount': -2}, {'action': 'click', 'element': 2},
                 {'action': 'type', 'element': 1, 'text': 'Python 实习'},
                 {'action': 'key', 'element': 1, 'keys': 'enter'}):
        out = await s.agent.execute_tool(ctx, 'computer_act', args, s.main)
        assert 'Done:' in out
    assert s.db.one('SELECT COUNT(*) n FROM approvals')['n'] == 1
    assert scroll.call_count == 1 and click.call_count == 1 and search.call_count == 2
    # The URL is re-verified with the control at dispatch, not just its label.
    assert click.call_args.kwargs['value'].endswith('/job_detail/1.html')
    assert 'DENIED:' in await s.agent.execute_tool(ctx, 'computer_act', {'action': 'click', 'element': 3}, s.main)
    assert 'DENIED:' in await s.agent.execute_tool(ctx, 'computer_act', {'action': 'click', 'x': 100, 'y': 100}, s.main)
    assert click.call_count == 1


@pytest.mark.parametrize('name', ['立即沟通', '投递简历', '发送', '打招呼', '联系 HR', 'Send message',
                                 'Apply now', '安全验证', '拖动滑块', '登 录', '发\u200b送', 'Ｓｅｎｄ'])
def test_dangerous_controls_denied_before_any_grant(cfg, name):
    s = Stack(cfg)
    a = Action('computer', 'click', 'write', target='same', run_id='r',
               params={'control': {'name': name, 'type': 'Hyperlink'}})
    s.sentinel.grant(a, 'always')
    assert s.sentinel.evaluate(a).verdict == 'deny'


async def test_decline_is_final_for_this_task_no_repeated_approvals(cfg, monkeypatch):
    s = Stack(cfg)
    capture = setup(s, monkeypatch)
    ctx = context(s)
    job, pending = await approve(s, ctx)
    s.sentinel.decide(pending['id'], False)
    assert (await job).startswith('DENIED:')
    out = await s.agent.execute_tool(ctx, 'computer_browse', {'url': 'https://zhipin.com/jobs'}, s.main)
    assert out.startswith('DENIED:')
    assert 'DENIED:' in await s.agent.execute_tool(ctx, 'computer_look', {}, s.main)
    assert 'DENIED:' in await s.agent.execute_tool(ctx, 'screen_look', {}, s.main)
    assert s.db.one('SELECT COUNT(*) n FROM approvals')['n'] == 1
    capture.assert_not_called()


async def test_expiry_window_switch_and_stop_do_not_fall_back_to_desktop_capture(cfg, monkeypatch):
    s = Stack(cfg)
    capture = setup(s, monkeypatch)
    ctx = context(s)
    job, pending = await approve(s, ctx)
    s.sentinel.decide(pending['id'], True)
    await job
    monkeypatch.setattr(computer, 'elements', lambda *a: {**window(), 'pid': 99})
    assert 'ERROR:' in await s.agent.execute_tool(ctx, 'computer_look', {}, s.main)
    assert capture.call_count == 1
    s.sentinel._browser_sessions[ctx.run_id]['expires'] = s.db.clock.now() - 1
    assert 'DENIED:' in await s.agent.execute_tool(ctx, 'computer_look', {}, s.main)
    assert capture.call_count == 1
    assert s.db.one('SELECT COUNT(*) n FROM approvals')['n'] == 1
    s.sentinel.set_computer_stopped(True)
    assert s.sentinel.evaluate(Action('computer', 'look', 'read', run_id=ctx.run_id)).verdict == 'deny'


async def test_cross_site_and_verification_stop_before_capture(cfg, monkeypatch):
    s = Stack(cfg)
    capture = setup(s, monkeypatch)
    ctx = context(s)
    job, pending = await approve(s, ctx)
    s.sentinel.decide(pending['id'], True)
    await job
    for url in ('https://evil.org', 'https://zhipin.com/web/user/'):
        monkeypatch.setattr(computer, 'elements', lambda *a, url=url: {**window(), 'url': url})
        assert 'ERROR:' in await s.agent.execute_tool(ctx, 'computer_look', {}, s.main)
    assert capture.call_count == 1
    assert not s.sentinel.browser_session(ctx.run_id)


@pytest.mark.parametrize('user_text', ['不要截图，先用新功能', '先试后台', 'background first'])
async def test_background_first_request_blocks_screenshot_approval(cfg, user_text):
    s = Stack(cfg)
    ctx = context(s)
    ctx.request = user_text
    assert '先后台' in await s.agent.execute_tool(ctx, 'computer_look', {}, s.main)
    assert '先后台' in await s.agent.execute_tool(ctx, 'screen_look', {}, s.main)
    assert not s.db.one('SELECT 1 FROM approvals')
    prompt = s.agent.system_prompt()
    assert 'ask ONCE with computer_browse' in prompt and '先用新功能' in prompt


def test_foreground_requires_background_failure_and_user_added_site(cfg):
    s = Stack(cfg)
    a = Action('computer', 'browse', 'write', run_id='r', params={
        'url': 'https://zhipin.com/jobs', 'hwnd': 42, 'pid': 73, 'process': 'msedge'})
    assert s.sentinel.evaluate(a).verdict == 'deny'
    site = add(s.db)
    assert s.sentinel.evaluate(a).verdict == 'deny'
    s.db.update('browser_sites', site['id'], state='needs_user')
    assert s.sentinel.evaluate(a).verdict == 'ask'


def test_search_runtime_rechecks_focus(monkeypatch):
    recorder = Mock(return_value='')
    monkeypatch.setattr(computer, '_run', recorder)
    computer.search_input('Python', window()['items'][0], hwnd=42, pid=73)
    script, env = recorder.call_args.args
    assert 'FocusedElement' in script and 'exit 6' in script and 'WISP_CU_NAME' in script
    assert env['WISP_CU_TEXT'] == 'Python'


def test_session_cannot_authorise_other_windows_tasks_or_unsafe_searches(cfg):
    s = Stack(cfg)
    add(s.db, state='needs_user')
    s.sentinel._browser_sessions['r'] = {**window(), 'expires': s.db.clock.now() + 1200,
                                       'task_id': None, 'goal_id': None}
    def decision(method, **params):
        p = {'hwnd': 42, 'pid': 73, 'foreground': True, **params}
        return s.sentinel.evaluate(Action('computer', method, 'write', run_id='r', params=p)).verdict
    assert decision('scroll') == 'allow'
    assert decision('scroll', pid=99) == 'deny'
    assert decision('look', hwnd=99) == 'deny'
    assert decision('click', x=1, y=2) == 'deny'
    assert decision('right_click', control=window()['items'][1]) == 'deny'
    assert decision('type', control=window()['items'][0], text='Python\n') == 'deny'
    assert decision('type', control={'type': 'Edit', 'name': 'Address and search bar'}, text='example.com') == 'deny'
    assert decision('key', keys='enter') == 'deny'
    assert decision('key', control=window()['items'][0], keys='ctrl+s') == 'deny'
    assert decision('click', control={'type': 'Hyperlink', 'name': 'Job'}) == 'deny'
    assert decision('click', control={'type': 'Hyperlink', 'name': 'Job', 'value': 'https://evil.org'}) == 'deny'
    assert decision('click', control={'type': 'Hyperlink', 'name': 'Job', 'value': 'https://zhipin.com/chat'}) == 'deny'
    for run_id, task_id in [('other', None), ('r', 999)]:
        assert s.sentinel.evaluate(Action('computer', 'scroll', 'write', run_id=run_id, task_id=task_id,
                                         params={'hwnd': 42, 'pid': 73, 'foreground': True})).verdict == 'deny'


async def test_login_process_exiting_immediately_is_not_success(cfg, monkeypatch):
    from types import SimpleNamespace
    from wisp import browser
    monkeypatch.setattr(browser, 'chrome_path', lambda: 'chrome.exe')
    monkeypatch.setattr(asyncio, 'create_subprocess_exec', AsyncMock(return_value=SimpleNamespace(returncode=0)))
    with pytest.raises(ValueError, match='profile'):
        await browser._plain_chrome(cfg.data_dir / 'browser-profile', 'https://zhipin.com/')
