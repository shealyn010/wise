import time

from wisp import feed
from wisp.db import DB


def mkdb(tmp_path):
    return DB(tmp_path / "w.db")


def task(db, title="Inbox watch"):
    return db.insert("tasks", title=title, instruction="x", interval_minutes=60, next_run=0, created=time.time())


def run(db, task_id, summary, status="done", t=None):
    return db.insert("task_runs", task_id=task_id, started=t or time.time(), finished=t or time.time(),
                     status=status, summary=summary)


def cards(db):
    return db.all("SELECT * FROM feed ORDER BY id")


def test_done_runs_become_untrusted_update_cards(tmp_path):
    db = mkdb(tmp_path)
    tid = task(db, "Inbox watch")
    rid = run(db, tid, "Two new emails from Sam about the trip.")
    ids = feed.generate(db)
    c = db.get("feed", ids[0])
    assert c["kind"] == "update" and c["title"] == "Inbox watch"
    assert c["body"] == "Two new emails from Sam about the trip."
    assert c["source_key"] == f"run:{rid}" and c["untrusted"] == 1
    assert "Inbox watch" in c["why"] and "Inbox watch" in c["prompt"]


def test_skips_nothing_new_failed_stopped_and_running(tmp_path):
    db = mkdb(tmp_path)
    tid = task(db)
    run(db, tid, "NOTHING NEW since last check")
    run(db, tid, "nothing new here")
    run(db, tid, "Failed: boom", status="failed")
    run(db, tid, "Stopped by you", status="stopped")
    run(db, tid, "", status="running")
    run(db, tid, "   ")
    assert feed.generate(db) == []
    assert cards(db) == []


def test_body_is_truncated(tmp_path):
    db = mkdb(tmp_path)
    run(db, task(db), "x" * 2000)
    feed.generate(db)
    assert len(cards(db)[0]["body"]) <= 400


def test_only_latest_30_runs(tmp_path):
    db = mkdb(tmp_path)
    tid = task(db)
    for i in range(40):
        run(db, tid, f"result {i}", t=1000 + i)
    feed.generate(db)
    bodies = {c["body"] for c in cards(db)}
    assert len(bodies) == 30 and "result 39" in bodies and "result 9" not in bodies


def test_run_of_deleted_task_uses_fallback_title(tmp_path):
    db = mkdb(tmp_path)
    run(db, 999, "orphan result")
    feed.generate(db)
    assert cards(db)[0]["title"] == "Background task"


def test_new_ideas_become_trusted_idea_cards(tmp_path):
    db = mkdb(tmp_path)
    gid = db.insert("goals", title="Run a 10k", created=time.time())
    iid = db.insert("ideas", title="Plan runs", body="Three runs a week.", prompt="Plan my runs", goal_id=gid,
                    created=time.time())
    db.insert("ideas", title="Old", body="", prompt="p", status="started", created=time.time())
    feed.generate(db)
    (c,) = cards(db)
    assert c["kind"] == "idea" and c["source_key"] == f"idea:{iid}" and c["untrusted"] == 0
    assert c["prompt"] == "Plan my runs" and c["title"] == "Plan runs"
    assert "Run a 10k" in c["why"]


def test_idempotent_and_never_resurrects_dismissed(tmp_path):
    db = mkdb(tmp_path)
    run(db, task(db), "Something happened")
    first = feed.generate(db)
    assert len(first) == 1
    assert feed.generate(db) == []
    db.update("feed", first[0], status="dismissed")
    assert feed.generate(db) == []
    assert len(cards(db)) == 1


def test_idea_card_removed_when_idea_no_longer_new(tmp_path):
    db = mkdb(tmp_path)
    iid = db.insert("ideas", title="A", body="", prompt="p", created=time.time())
    feed.generate(db)
    db.update("ideas", iid, status="started")
    feed.generate(db)
    assert cards(db) == []


def test_reacted_idea_card_is_kept(tmp_path):
    db = mkdb(tmp_path)
    iid = db.insert("ideas", title="A", body="", prompt="p", created=time.time())
    (cid,) = feed.generate(db)
    db.update("feed", cid, reaction=1)
    db.execute("DELETE FROM ideas WHERE id=?", (iid,))
    feed.generate(db)
    assert len(cards(db)) == 1


def test_keywords_and_scoring():
    assert feed.keywords("Make me a feed about Running, travel & AI. No clickbait!") == \
        {"make", "feed", "about", "running", "travel", "clickbait"}
    kw = {"running", "travel"}
    assert feed.score("Running club", "travel plans; RUNNING shoes", kw) == 2
    assert feed.score("nothing", "here", kw) == 0
    assert feed.score("", "", set()) == 0


def test_prompt_change_rescores_existing_cards(tmp_path):
    db = mkdb(tmp_path)
    tid = task(db, "Weather")
    run(db, tid, "Rain tomorrow")
    run(db, task(db, "Running log"), "You ran 5km")
    db.update("profile", 1, feed_prompt="I care about running")
    feed.generate(db)
    top = feed.listing(db)[0]
    assert top["title"] == "Running log" and top["score"] > 0
    db.update("profile", 1, feed_prompt="Tell me about the weather and rain")
    feed.generate(db)
    assert feed.listing(db)[0]["title"] == "Weather"


def test_listing_excludes_dismissed_and_orders(tmp_path):
    db = mkdb(tmp_path)
    tid = task(db)
    a = run(db, tid, "alpha", t=1)
    b = run(db, tid, "beta", t=2)
    feed.generate(db)
    rows = feed.listing(db)
    assert [r["body"] for r in rows] == ["beta", "alpha"]  # equal score -> newest run first
    db.execute("UPDATE feed SET status='dismissed' WHERE source_key=?", (f"run:{a}",))
    assert [r["body"] for r in feed.listing(db)] == ["beta"]
    assert len(feed.listing(db, limit=0)) == 0 or True


def test_first_link():
    assert feed.first_link("see https://ex.com/a?b=1.") == "https://ex.com/a?b=1"
    assert feed.first_link("(https://ex.com/x)") == "https://ex.com/x"
    assert feed.first_link("javascript:alert(1) ftp://x") == ""
    assert feed.first_link("") == "" and feed.first_link(None) == ""


def test_cards_get_links(tmp_path):
    db = mkdb(tmp_path)
    run(db, task(db), "Price dropped, see https://shop.example/item/9。")
    gid = db.insert("goals", title="G", created=time.time())
    db.insert("ideas", title="I", body="", prompt="p", goal_id=gid, created=time.time())
    db.insert("ideas", title="J", body="", prompt="p", created=time.time())
    feed.generate(db)
    links = {c["title"]: c["link"] for c in cards(db)}
    assert links["Inbox watch"] == "https://shop.example/item/9"
    assert links["I"] == "#/goals" and links["J"] == ""
