"""Demo data: Chinese samples, clearing for good, and never touching real data."""
from fastapi.testclient import TestClient

from conftest import Stack
from wisp import connectors as C
from wisp.app import create_app
from wisp.db import DB


def test_clear_removes_only_samples_and_they_never_come_back(cfg):
    s = Stack(cfg)
    assert C.demo_counts(s.db) == {"mail": 6, "calendar": 4, "enabled": True}
    real = C.mail_receive(s.db, "boss@work.example", "Real mail", "hi", emit=False)
    s.db.update("mail", real, source="imap", account="me@qq.com", uid=1)
    mine = C.calendar_create(s.db, "My own event", "2026-12-01T10:00")
    assert C.clear_demo(s.db) == {"mail": 6, "calendar": 4, "enabled": True, "feed": 0}
    assert [m["id"] for m in s.db.all("SELECT id FROM mail")] == [real]
    assert [e["id"] for e in s.db.all("SELECT id FROM calendar")] == [mine]
    s.db.execute("DELETE FROM mail")  # even an empty inbox doesn't bring the samples back
    C.seed(s.db)
    assert C.demo_counts(s.db) == {"mail": 0, "calendar": 0, "enabled": False}


def test_switching_to_chinese_reseeds_untouched_samples_in_chinese(cfg):
    app = create_app(cfg)
    with TestClient(app, headers={"X-Wisp": "1"}) as c:
        c.put("/api/profile", json={"language": "zh"})
        db = app.state.db
        subjects = [m["subject"] for m in db.all("SELECT subject FROM mail WHERE source='demo'")]
        assert "团建日期定一下" in subjects and len(subjects) == 6
        assert {e["title"] for e in db.all("SELECT title FROM calendar WHERE source='demo'")} >= {"每周计划", "洗牙"}
        assert c.get("/api/demo").json() == {"mail": 6, "calendar": 4, "enabled": True}
        assert c.post("/api/demo/clear").json()["mail"] == 6
        assert c.get("/api/demo").json() == {"mail": 0, "calendar": 0, "enabled": False}
        c.put("/api/profile", json={"language": "en"})
        assert c.get("/api/demo").json()["mail"] == 0  # cleared stays cleared
        assert c.post("/api/demo/clear", headers={"X-Wisp": ""}).status_code == 403


def test_demo_mail_the_user_already_opened_is_left_alone(cfg):
    s = Stack(cfg)
    s.db.execute("UPDATE mail SET unread=0 WHERE id=1")
    C.relocalize_demo(s.db)
    assert s.db.get("mail", 1) is not None


def test_old_database_marks_only_the_original_sample_events(cfg):
    db = DB(cfg.db_path)
    db._conn.execute("ALTER TABLE calendar DROP COLUMN source")
    db._conn.execute("INSERT INTO calendar (title, start, end, location) VALUES ('Weekly planning', '2026-12-01T09:00', '2026-12-01T09:30', '')")
    db._conn.execute("INSERT INTO calendar (title, start, end, location) VALUES ('Weekly planning', '2026-12-02T09:00', '2026-12-02T09:30', 'Office')")
    db = DB(cfg.db_path)  # upgrade
    rows = {(r["location"], r["source"]) for r in db.all("SELECT location, source FROM calendar")}
    assert rows == {("", "demo"), ("Office", "user")}


def test_clearing_also_drops_feed_cards_about_sample_mail(cfg):
    s = Stack(cfg)
    s.db.insert("feed", kind="update", title="Inbox", body="• Team offsite (dana@teammail.example)", why="", prompt="",
                source_key="run:99", untrusted=1, created=0)
    keep = s.db.insert("feed", kind="update", title="Inbox", body="• Real mail (boss@work.example)", why="", prompt="",
                       source_key="run:98", untrusted=1, created=0)
    assert C.clear_demo(s.db)["feed"] == 1
    assert [f["id"] for f in s.db.all("SELECT id FROM feed WHERE status='new'")] == [keep]
    from wisp import feed
    feed.generate(s.db)  # the hidden card doesn't come back from its background run
    assert [f["id"] for f in s.db.all("SELECT id FROM feed WHERE status='new' AND kind='update'")] == [keep]


def test_feed_ranks_chinese_prompts(cfg):
    from wisp import feed
    kw = feed.keywords("简短好读的动态：我的目标、收件箱和后台任务。不要标题党。")
    assert "目标" in kw and "我的" not in kw
    assert feed.score("收件箱有 3 封新邮件", "", kw) > feed.score("天气不错", "", kw)


def test_feed_prompt_default_follows_language_but_keeps_user_additions(cfg):
    from wisp import feed
    s = Stack(cfg)
    s.db.update("profile", 1, language="zh", feed_prompt=feed.EN_PROMPT + "用中文生成回复")
    feed.localize_prompt(s.db)
    assert s.db.profile()["feed_prompt"] == feed.ZH_PROMPT + "用中文生成回复"
    s.db.update("profile", 1, feed_prompt="Only crypto news")  # the user's own prompt is never rewritten
    feed.localize_prompt(s.db)
    assert s.db.profile()["feed_prompt"] == "Only crypto news"
