"""Feed generation and listing: reconciles background tasks and ideas into a curated feed."""
import re

from .db import DB
from .lang import is_zh

URL_RE = re.compile(r"https?://[^\s<>\"'`)\]]+")


def first_link(text: str) -> str:
    """First http(s) URL in text, without trailing punctuation;  if none."""
    m = URL_RE.search(text or "")
    return m.group(0).rstrip(".,;:!?。，；：！？") if m else ""


CJK_RUN = re.compile(r"[一-鿿]{2,}")
CJK_STOP = {"我的", "不要", "一个", "关于", "以及", "生成", "回复", "用中", "中文", "文生", "成回", "好读", "简短"}
EN_PROMPT = "A short, skimmable feed about my goals, inbox and background tasks. No clickbait."
ZH_PROMPT = "简短好读的动态：我的目标、收件箱和后台任务。不要标题党。"


def keywords(text: str) -> set[str]:
    """Significant words: English words of 4+ letters, and two-character pieces of Chinese text."""
    words = {w for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) >= 4}
    for run in CJK_RUN.findall(text):
        words |= {run[i:i + 2] for i in range(len(run) - 1)} - CJK_STOP
    return words


def score(title: str, body: str, kw: set[str]) -> int:
    """Count distinct keywords found in title and body (whole English words; Chinese pieces as substrings)."""
    if not kw:
        return 0
    text = title + " " + body
    tokens = set(re.findall(r"[a-z0-9]+", text.lower()))
    return sum(1 for k in kw if ((k in text) if CJK_RUN.fullmatch(k) else (k in tokens)))


def localize_prompt(db) -> None:
    """Swap the default feed prompt (only the default part; anything the user added stays) to the UI language."""
    p = db.profile()
    cur, zh = p.get("feed_prompt") or "", p.get("language") == "zh"
    old, new = (EN_PROMPT, ZH_PROMPT) if zh else (ZH_PROMPT, EN_PROMPT)
    if cur.startswith(old):
        db.update("profile", 1, feed_prompt=new + cur[len(old):])


def generate(db: DB) -> list[int]:
    """Reconcile cards, return ids of NEWLY inserted cards."""
    new_ids = []

    # a. Update cards from background task runs
    runs = db.all("SELECT * FROM task_runs ORDER BY id DESC LIMIT 30")
    for run in runs:
        if run["status"] != "done":
            continue
        summary = run["summary"].strip()
        if not summary or summary.lower().startswith("nothing new"):
            continue
        source_key = f"run:{run['id']}"
        if db.one("SELECT id FROM feed WHERE source_key=?", (source_key,)):
            continue
        task = db.one("SELECT title FROM tasks WHERE id=?", (run["task_id"],))
        zh = is_zh(db)
        title = task["title"] if task else ("后台任务" if zh else "Background task")
        body = summary[:400]
        why = f"来自你的后台任务「{title}」" if zh else f"From your background task “{title}”"
        prompt = f"详细说说我的任务「{title}」最新的结果" if zh else f"Tell me more about the latest result of my task “{title}”"
        created = run["finished"] or run["started"]
        new_ids.append(db.insert("feed", kind="update", title=title, body=body, why=why, prompt=prompt,
                                 source_key=source_key, untrusted=1, created=created,
                                 link=first_link(summary)))

    # b. Idea cards
    ideas = db.all("SELECT * FROM ideas WHERE status='new'")
    for idea in ideas:
        source_key = f"idea:{idea['id']}"
        if db.one("SELECT id FROM feed WHERE source_key=?", (source_key,)):
            continue
        goal = db.one("SELECT title FROM goals WHERE id=?", (idea["goal_id"],)) if idea["goal_id"] else None
        if is_zh(db):
            why = f"来自你的目标「{goal['title']}」" if goal else "根据你的目标、收件箱和日历推荐"
        else:
            why = f"For your goal “{goal['title']}”" if goal else "Suggested from your goals, inbox and calendar"
        new_ids.append(db.insert("feed", kind="idea", title=idea["title"], body=idea["body"], prompt=idea["prompt"],
                                 source_key=source_key, untrusted=0, why=why, created=db.clock.now(),
                                 link="#/goals" if goal else ""))

    # c. Remove stale idea cards
    stale_ids = []
    feed_ideas = db.all("SELECT id, source_key FROM feed WHERE kind='idea' AND status='new' AND reaction=0")
    for f_idea in feed_ideas:
        try:
            idea_id = int(f_idea["source_key"].split(":")[1])
        except (ValueError, IndexError):
            continue
        idea = db.one("SELECT id, status FROM ideas WHERE id=?", (idea_id,))
        if not idea or idea["status"] != "new":
            stale_ids.append(f_idea["id"])
    if stale_ids:
        placeholders = ",".join("?" for _ in stale_ids)
        db.execute(f"DELETE FROM feed WHERE id IN ({placeholders})", stale_ids)

    # d. Rescore
    kw = keywords(db.profile()["feed_prompt"])
    new_cards = db.all("SELECT id, title, body FROM feed WHERE status='new'")
    for card in new_cards:
        db.update("feed", card["id"], score=score(card["title"], card["body"], kw))

    return new_ids


def listing(db: DB, limit: int = 50) -> list[dict]:
    """Return active feed cards ordered by relevance."""
    return db.all(
        "SELECT * FROM feed WHERE status='new' ORDER BY score DESC, created DESC, id DESC LIMIT ?",
        (limit,)
    )
