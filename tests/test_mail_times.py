from datetime import datetime, timezone

from fastapi.testclient import TestClient

from conftest import Stack
from wisp.app import create_app
from wisp.clock import SimClock, resolve_tz
from wisp.tools import RunContext


def clock():
    c = SimClock(datetime(2030, 1, 2, 16, 30, tzinfo=timezone.utc).timestamp())
    c.tz = resolve_tz('Asia/Shanghai')
    return c


def test_mail_date_uses_users_midnight_and_clock():
    c = clock()  # Jan 3 00:30, rather than Jan 2 on the UTC clock
    assert c.short_stamp(c.now() - 60) == '00:29'
    assert c.short_stamp(c.now() - 3600) == '2030-01-02 23:30'
    c.advance(days=1)
    assert c.short_stamp(c.now() - 86400) == '2030-01-03 00:30'


async def test_mail_tool_includes_timestamp_in_users_zone(cfg):
    s = Stack(cfg, clock=clock())
    s.db.clock.tz = resolve_tz('Asia/Shanghai')
    s.db.execute('DELETE FROM mail')
    for subject, delta in [('today', 60), ('yesterday', 3600)]:
        s.db.insert('mail', folder='inbox', sender='a@example.com', recipient='me@example.com', body='',
                    subject=subject, ts=s.db.clock.now()-delta)
    ctx = RunContext(s.db, s.bus, s.sentinel, cfg.workspace, 'time', s.main)
    text = await s.agent.execute_tool(ctx, 'mail_list', {}, None)
    assert '00:29' in text and '2030-01-02 23:30' in text
    assert ctx.tainted and ctx.untrusted_seen


def test_mail_ui_api_has_same_local_time_and_sanitized_subject(cfg):
    app = create_app(cfg, clock=clock())
    app.state.db.update('profile', 1, timezone='Asia/Shanghai')
    app.state.db.apply_timezone()
    app.state.db.execute('DELETE FROM mail')
    app.state.db.insert('mail', folder='inbox', sender='<script>sender</script>', subject='login code: 774411',
                        recipient='me@example.com', body='private body', ts=app.state.db.clock.now()-60)
    with TestClient(app) as client:
        row = client.get('/api/mail/messages').json()[0]
        assert row['received_at'] == '00:29'
        assert '774411' not in row['subject'] and 'body' not in row
