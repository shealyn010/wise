"""The user's time zone (Settings) drives every 'now' / 'today', not the computer's."""
from datetime import datetime, timezone

from fastapi.testclient import TestClient

from conftest import Stack
from wisp import proactive as P
from wisp.app import create_app
from wisp.clock import SimClock, available_zones, resolve_tz
from wisp.tools import parse_when

# 2026-11-30 10:09 UTC = 18:09 in Beijing (the computer here may be set to anything, e.g. US Pacific)
T = datetime(2026, 11, 30, 10, 9, tzinfo=timezone.utc).timestamp()


def shanghai(cfg):
    s = Stack(cfg, clock=SimClock(T))
    s.db.update("profile", 1, timezone="Asia/Shanghai")
    s.db.apply_timezone()
    return s


def test_clock_uses_the_users_zone(cfg):
    s = shanghai(cfg)
    assert s.db.clock.dt() == datetime(2026, 11, 30, 18, 9)
    assert s.db.clock.zone_label() == "Asia/Shanghai, UTC+8"
    assert "Asia/Shanghai" in available_zones() and resolve_tz("") is None


def test_the_model_is_told_the_users_time(cfg):
    s = shanghai(cfg)
    prompt = s.agent.system_prompt()
    assert "Now: Monday 2026-11-30 18:09." in prompt and "Time zone: Asia/Shanghai, UTC+8" in prompt


def test_push_window_and_checkins_follow_the_users_zone(cfg):
    s = shanghai(cfg)  # 18:09 in Beijing
    P.put(s.db, {"window": ["07:00", "22:00"], "looks": ["18:00"]})
    assert P.in_window(s.db)
    slot = s.scheduler.checkin.due_slot(s.db.clock.now())
    assert slot == datetime(2026, 11, 30, 10, 0, tzinfo=timezone.utc).timestamp()  # 18:00 Beijing


def test_times_the_agent_writes_are_read_in_the_users_zone(cfg):
    tz = resolve_tz("Asia/Shanghai")
    assert parse_when("2026-12-01T09:00", 0, tz) == datetime(2026, 12, 1, 1, 0, tzinfo=timezone.utc).timestamp()


def test_api(cfg):
    cfg.scheduler_enabled = False
    app = create_app(cfg)
    with TestClient(app, headers={"X-Wisp": "1"}) as c:
        assert "Asia/Shanghai" in c.get("/api/timezones").json()["zones"]
        assert c.put("/api/profile", json={"timezone": "Mars/Base"}).status_code == 400
        assert c.put("/api/profile", json={"timezone": "Asia/Shanghai"}).json()["timezone"] == "Asia/Shanghai"
        assert app.state.db.clock.zone_label().startswith("Asia/Shanghai")
        assert c.put("/api/profile", json={"timezone": ""}).json()["timezone"] == ""
        assert app.state.db.clock.tz is None
