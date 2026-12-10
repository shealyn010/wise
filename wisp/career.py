"""Job search: a pool of postings the agent keeps for the user's own search, so a long-running goal can find, re-check
and push jobs without repeating itself.

Why it exists (2026-12-09): "push me suitable jobs" sounds like a daily search, but what makes it work over weeks is
state. The same posting turns up on several sites; a job already pushed must not be pushed again; a posting gets
taken down or its requirements change; the user turns one down for a reason that should shape the next search. None
of that is safe to leave to the model's memory of earlier runs, so it lives here, decided by code:

- `job_save` dedupes on company + title + city (normalised); a repeat adds the URL as another source, and a changed
  JD is reported (the fit needs a fresh look). A closed job seen again on another site stays closed: repost sites
  keep stale listings, and the source taking it down is the better evidence.
- `job_check` re-fetches saved postings through the normal web_fetch (Sentinel decides, the Runs page shows it):
  404/410 or a "no longer open" phrase closes the job; when most of the saved requirement lines are gone from the
  page, the JD is flagged as changed.
- `job_push` (goal runs only) tells the user through goal_notify and marks the jobs pushed in the same step; jobs
  pushed before, closed or turned down are refused, so a job reaches the user once.
- `job_update` is the user's own call (status, a reason for turning a job down): reasons shape later searches, so
  after outside content it asks like any lasting change. Saving postings doesn't: a posting is labelled data, and
  everything read back from the pool is wrapped as outside content.

Nothing here applies for a job or writes to anyone; applying stays with the user.
"""
from __future__ import annotations

import hashlib
import re
import unicodedata

STATUSES = ("new", "interested", "applied", "interview", "offer", "declined", "rejected", "closed")
OPEN = ("new", "interested", "applied", "interview", "offer")
PUSHABLE = ("new", "interested")
# Phrases a job board shows on a posting that is gone (Chinese and English boards).
CLOSED_PHRASES = ("职位已下线", "职位已关闭", "职位已失效", "该职位已下线", "该职位已关闭", "该职位已停止招聘", "岗位已下线", "岗位已关闭", "停止招聘", "已停止招聘",
                  "暂停招聘", "招聘已结束", "职位不存在", "no longer accepting", "no longer available",
                  "position has been filled", "this job has expired", "job is closed", "posting has closed")
CHECK_BATCH = 8
JD_CHARS = 6000
JD_GONE = 0.5  # fewer than half of the saved requirement lines still on the page: the JD changed


def key(company: str, title: str, city: str) -> str:
    def norm(s: str) -> str:
        s = unicodedata.normalize("NFKC", str(s or "")).lower()
        return re.sub(r"[\s\-_/·•|,，.。:：;；()（）\[\]【】]+", "", s)
    return f"{norm(company)}|{norm(title)}|{norm(city)}"


def _lines(jd: str) -> list[str]:
    """The JD's substantive lines (requirements, duties), whitespace-normalised, at most 40."""
    out = []
    for raw in re.split(r"[\n。；;]+", str(jd or "")):
        line = re.sub(r"\s+", "", unicodedata.normalize("NFKC", raw)).lower()
        line = re.sub(r"^[\d一二三四五六七八九十]+[、.)）]", "", line)
        if len(line) >= 8 and line not in out:
            out.append(line)
    return out[:40]


def still_there(jd: str, page: str) -> float:
    """Share of the saved JD's lines that still appear on the page (1.0 when there is nothing to compare)."""
    lines = _lines(jd)
    if not lines:
        return 1.0
    flat = re.sub(r"\s+", "", unicodedata.normalize("NFKC", page)).lower()
    return sum(1 for ln in lines if ln in flat) / len(lines)


def more_specific(old: str, new: str) -> bool:
    """new is a page under old (a list page, then the posting: /jobs -> /jobs/1). Found in a real run (2026-12-09):
    the model saved the list page as the posting's link, so job_check never saw the posting taken down."""
    from urllib.parse import urlsplit
    a, b = urlsplit(old), urlsplit(new)
    return bool(old) and (a.netloc == b.netloc and b.path.startswith(a.path.rstrip("/") + "/") and len(b.path) > len(a.path)
                          or boss_detail(new) and not boss_detail(old))


def boss_detail(url: str) -> bool:
    from urllib.parse import urlsplit
    u = urlsplit(url)
    return (u.hostname or "").lower().rstrip(".") in ("zhipin.com", "www.zhipin.com") and bool(
        re.fullmatch(r"/job_detail/[A-Za-z0-9_-]+\.html", u.path))


def says_closed(text: str) -> bool:
    return any(p in str(text or "").lower() for p in CLOSED_PHRASES)


def _hash(jd: str) -> str:
    return hashlib.sha1("\n".join(_lines(jd)).encode()).hexdigest()[:16] if _lines(jd) else ""


def log(db, job_id: int, kind: str, text: str, run_id: str | None = None) -> None:
    db.insert("job_events", job_id=job_id, kind=kind, text=text[:500], run_id=run_id or "", ts=db.clock.now())


def _day(db, ts) -> str:
    return db.clock.local(ts).strftime("%m-%d") if ts else "-"


def _row(db, j: dict) -> str:
    bits = [f"#{j['id']} {j['company']} · {j['title']}" + (f" · {j['city']}" if j["city"] else ""),
            f"[{j['status']}]"]
    if j["pushed_at"]:
        bits.append(f"pushed {_day(db, j['pushed_at'])}")
    if j["changed_at"] and (not j["pushed_at"] or j["changed_at"] > j["pushed_at"]):
        bits.append(f"JD changed {_day(db, j['changed_at'])}")
    if j["reason"]:
        bits.append(f"reason: {j['reason']}")
    if j["fit"]:
        bits.append(f"fit: {j['fit']}")
    return " ".join(bits) + (f"\n   {j['url']}" if j["url"] else "")


# -- argument checks (run before the Sentinel) ------------------------------------------------------------------
def validate_save(a: dict) -> str | None:
    for f, n in (("company", 80), ("title", 120)):
        if not isinstance(a.get(f), str) or not 0 < len(a[f].strip()) <= n:
            return f"{f} must be 1-{n} characters"
    for f, n in (("city", 40), ("url", 500), ("source", 80), ("fit", 400), ("jd", 20000)):
        if a.get(f) is not None and not (isinstance(a[f], str) and len(a[f]) <= n):
            return f"{f} must be text up to {n} characters"
    if a.get("url") and not re.match(r"^https?://", a["url"]):
        return "url must start with http:// or https://"
    if a.get("url"):
        from urllib.parse import urlsplit
        host = (urlsplit(a["url"]).hostname or "").lower().rstrip(".")
        if (host == "zhipin.com" or host.endswith(".zhipin.com")) and not boss_detail(a["url"]):
            return "Boss 岗位请保存自己的详情页链接 https://www.zhipin.com/job_detail/<id>.html，可用 browser_read links=true 获取"
    return None


def validate_update(a: dict) -> str | None:
    ids = a.get("ids")
    if not isinstance(ids, list) or not 1 <= len(ids) <= 20 or not all(isinstance(i, int) for i in ids):
        return "ids must be a list of 1-20 job ids"
    if a.get("status") is not None and a["status"] not in STATUSES:
        return "status must be one of " + ", ".join(STATUSES)
    for f, n in (("reason", 300), ("notes", 1000)):
        if a.get(f) is not None and not (isinstance(a[f], str) and len(a[f]) <= n):
            return f"{f} must be text up to {n} characters"
    if a.get("status") is None and a.get("reason") is None and a.get("notes") is None:
        return "give status, reason or notes"
    return None


def validate_push(a: dict) -> str | None:
    ids = a.get("ids")
    if not isinstance(ids, list) or not 1 <= len(ids) <= 10 or not all(isinstance(i, int) for i in ids):
        return "ids must be a list of 1-10 job ids"
    if not isinstance(a.get("text"), str) or not 0 < len(a["text"].strip()) <= 2000:
        return "text must be 1-2000 characters"
    return None


# -- tools --------------------------------------------------------------------------------------------------------
async def save(ctx, a: dict) -> str:
    db, now = ctx.db, ctx.db.clock.now()
    company, title, city = a["company"].strip(), a["title"].strip(), str(a.get("city") or "").strip()
    url, jd = str(a.get("url") or "").strip(), str(a.get("jd") or "")[:JD_CHARS]
    k = key(company, title, city)
    old = db.one("SELECT * FROM jobs WHERE dedupe_key=?", (k,))
    closed = says_closed(jd)  # the text saved for the posting says it's gone
    if old is None:
        jid = db.insert("jobs", dedupe_key=k, company=company, title=title, city=city, url=url,
                        source=str(a.get("source") or "")[:80], jd=jd, jd_hash=_hash(jd),
                        fit=str(a.get("fit") or "")[:400], status="closed" if closed else "new",
                        untrusted=int(bool(ctx.untrusted_seen)), first_seen=now, updated=now,
                        closed_at=now if closed else None)
        log(db, jid, "saved", f"{company} · {title} ({url or 'no link'})", ctx.run_id)
        ctx.bus.publish("jobs")
        return f"Saved job #{jid} (" + ("closed: the posting says it's no longer open)." if closed else "new).")
    changes, notes = {"updated": now}, []
    urls = [u for u in [old["url"], *old["other_urls"].split("\n")] if u]
    if url and url not in urls:
        if more_specific(old["url"], url):  # the posting's own page instead of the list it was found on
            changes["url"] = url
            notes.append(f"its link is now the posting itself, {url}")
            log(db, old["id"], "link", f"{old['url']} → {url}", ctx.run_id)
        elif old["url"]:
            changes["other_urls"] = "\n".join([*old["other_urls"].split("\n"), url]).strip()
            notes.append(f"also posted at {url}")
            log(db, old["id"], "duplicate", f"same job at {url}", ctx.run_id)
        else:
            changes["url"] = url
            notes.append(f"link saved: {url}")
    if closed and old["status"] != "closed":
        changes.update(status="closed", closed_at=now)
        notes.append("the posting says it's no longer open: closed, won't be pushed")
        log(db, old["id"], "closed", "the saved posting text says it's closed", ctx.run_id)
    elif jd and old["jd_hash"] and _hash(jd) != old["jd_hash"]:
        changes.update(jd=jd, jd_hash=_hash(jd), changed_at=now)
        notes.append("the JD changed since it was saved: check the fit again")
        log(db, old["id"], "jd_changed", "a newer JD was saved", ctx.run_id)
    elif jd and not old["jd"]:
        changes.update(jd=jd, jd_hash=_hash(jd))
    if a.get("fit"):
        changes["fit"] = str(a["fit"])[:400]
    if old["status"] == "closed":  # repost sites keep stale listings: the source taking it down wins
        notes.append(f"it was taken down at its source on {_day(db, old['closed_at'])}, so it stays closed; "
                     "the user can reopen it if it is really hiring again")
    db.update("jobs", old["id"], **changes)
    ctx.bus.publish("jobs")
    tail = f" ({'; '.join(notes)})" if notes else " (nothing new)"
    pushed = f", already pushed {_day(db, old['pushed_at'])}" if old["pushed_at"] else ""
    return f"Already saved as #{old['id']} [{old['status']}{pushed}]{tail}."


async def list_jobs(ctx, a: dict) -> str:
    db = ctx.db
    where, args = [], []
    status = a.get("status")
    if status == "open":
        where.append(f"status IN ({','.join('?' * len(OPEN))})")
        args += OPEN
    elif status:
        where.append("status=?")
        args.append(status)
    if a.get("unpushed"):
        where.append(f"pushed_at IS NULL AND status IN ({','.join('?' * len(PUSHABLE))})")
        args += PUSHABLE
    if q := str(a.get("query") or "").strip():
        where.append("(company LIKE ? OR title LIKE ? OR city LIKE ?)")
        args += [f"%{q}%"] * 3
    limit = max(1, min(int(a.get("limit") or 30), 100))
    rows = db.all("SELECT * FROM jobs" + (" WHERE " + " AND ".join(where) if where else "")
                  + " ORDER BY id DESC LIMIT ?", (*args, limit + 1))
    total = db.one("SELECT COUNT(*) n FROM jobs")["n"]
    if not rows:
        return "No saved jobs match." + ("" if total else " The pool is empty: save postings with job_save.")
    out = [_row(db, j) for j in rows[:limit]]
    if len(rows) > limit:
        out.append(f"(more: raise limit, or narrow by status/query; {total} jobs saved in all)")
    declined = db.all("SELECT company, title, reason FROM jobs WHERE status='declined' AND reason!='' "
                      "ORDER BY updated DESC LIMIT 8")
    if declined and status != "declined":
        out.append("Turned down by the user (use these reasons when judging fit):")
        out += [f"- {d['company']} · {d['title']}: {d['reason']}" for d in declined]
    return "\n".join(out)


def validate_detail(a: dict) -> str | None:
    return None if isinstance(a.get("id"), int) else "id must be a job id (from job_list)"


async def detail(ctx, a: dict) -> str:
    """One saved job in full: the JD as saved, its status, the user's notes and what happened to it."""
    db = ctx.db
    j = db.get("jobs", a["id"])
    if j is None:
        return f"ERROR: no job #{a['id']}. Find it with job_list query=…"
    out = [_row(db, j)]
    if j["notes"]:
        out.append(f"notes: {j['notes']}")
    others = [u for u in str(j["other_urls"] or "").split() if u]
    if others:
        out.append("also posted at: " + " ".join(others))
    events = db.all("SELECT kind, ts FROM job_events WHERE job_id=? ORDER BY id DESC LIMIT 5", (j["id"],))
    if events:
        out.append("history: " + "; ".join(f"{_day(db, e['ts'])} {e['kind']}" for e in events))
    jd = str(j["jd"] or "").strip()
    out.append("JD (as saved):\n" + jd if jd else
               "JD: none saved" + ("; open the posting's link (browser_read) for it" if j["url"] else ""))
    if jd and len(jd) < 200 and j["url"]:
        out.append("(the saved JD is short: open the link with browser_read for the full posting)")
    return "\n".join(out)


def _page(result: str) -> tuple[int | None, str]:
    head = re.search(r"(?:^|\n)HTTP (\d{3}) [^\n]*\n", result)
    if not head:
        return None, result
    body = result[head.end():]
    return int(head[1]), body.removesuffix("\n</untrusted>")


async def check(ctx, a: dict) -> str:
    """Re-fetch open postings (the ids given, else the least recently checked) and record what changed."""
    from . import connectors as C
    db, now = ctx.db, ctx.db.clock.now()
    ids = [int(i) for i in (a.get("ids") or [])][:CHECK_BATCH]
    if ids:
        rows = [r for i in ids if (r := db.get("jobs", i))]
    else:
        rows = db.all(f"SELECT * FROM jobs WHERE url!='' AND status IN ({','.join('?' * len(OPEN))}) "
                      "ORDER BY COALESCE(last_checked, 0), id LIMIT ?", (*OPEN, CHECK_BATCH))
    if not rows:
        return "No open jobs with a link to check."
    out = []
    for j in rows:
        if not j["url"]:
            out.append(f"#{j['id']}: no link to check")
            continue
        token = C.NESTED_FETCH_CHARS.set(30_000)
        try:
            from .browser import find_site
            reader = "browser_read" if find_site(db, j["url"]) else "web_fetch"
            result = await ctx.call_tool(reader, {"url": j["url"]})
        finally:
            C.NESTED_FETCH_CHARS.reset(token)
        code, page = _page(result)
        changes = {"last_checked": now}
        if code is None:
            out.append(f"#{j['id']}: couldn't check ({result.splitlines()[0][:120] if result else 'no answer'}); "
                       "left as it was")
        elif code in (404, 410) or (code == 200 and any(p in page.lower() for p in CLOSED_PHRASES)):
            if j["status"] != "closed":
                changes.update(status="closed", closed_at=now)
                log(db, j["id"], "closed", f"HTTP {code}" + (" (page says it's closed)" if code == 200 else ""),
                    ctx.run_id)
            out.append(f"#{j['id']} {j['company']} · {j['title']}: CLOSED (HTTP {code}); won't be pushed")
        elif code >= 400:
            out.append(f"#{j['id']}: HTTP {code}, couldn't tell; left as it was")
        else:
            share = still_there(j["jd"], page)
            if share < JD_GONE and not (j["changed_at"] and j["last_checked"] and j["changed_at"] >= j["last_checked"]):
                changes["changed_at"] = now
                log(db, j["id"], "jd_changed", f"{share:.0%} of the saved JD lines still on the page", ctx.run_id)
                out.append(f"#{j['id']} {j['company']} · {j['title']}: open, but the JD looks CHANGED "
                           f"({share:.0%} of the saved lines remain). Read it again and job_save the new JD.")
            else:
                out.append(f"#{j['id']} {j['company']} · {j['title']}: still open")
        db.update("jobs", j["id"], **changes)
    ctx.bus.publish("jobs")
    return "\n".join(out)


async def update(ctx, a: dict) -> str:
    db, now = ctx.db, ctx.db.clock.now()
    out = []
    for jid in a["ids"]:
        j = db.get("jobs", int(jid))
        if j is None:
            out.append(f"#{jid}: no such job")
            continue
        changes = {"updated": now}
        if a.get("status"):
            changes["status"] = a["status"]
            if a["status"] == "closed":
                changes["closed_at"] = now
        if a.get("reason") is not None:
            changes["reason"] = a["reason"].strip()
        if a.get("notes") is not None:
            changes["notes"] = a["notes"].strip()
        db.update("jobs", j["id"], **changes)
        log(db, j["id"], "status" if a.get("status") else "note",
            (f"{j['status']} → {a['status']}" if a.get("status") else "") + (f" ({a['reason']})" if a.get("reason")
                                                                             else ""), ctx.run_id)
        out.append(f"#{j['id']} {j['company']} · {j['title']}: {changes.get('status', j['status'])}")
    ctx.bus.publish("jobs")
    return "\n".join(out)


async def push(ctx, a: dict, notify) -> str:
    """Tell the user about these jobs (through goal_notify) and mark them pushed, or refuse the ones that can't go."""
    db = ctx.db
    ok, refused = [], []
    for jid in dict.fromkeys(int(i) for i in a["ids"]):
        j = db.get("jobs", jid)
        if j is None:
            refused.append(f"#{jid}: no such job")
        elif j["pushed_at"]:
            refused.append(f"#{jid}: already pushed {_day(db, j['pushed_at'])}")
        elif j["status"] not in PUSHABLE:
            refused.append(f"#{jid}: it is {j['status']}")
        else:
            ok.append(j)
    if not ok:
        return "ERROR: nothing to push. " + "; ".join(refused)
    text = a["text"].strip() + "\n\n" + "\n".join(
        f"#{j['id']} {j['company']} · {j['title']}" + (f" · {j['city']}" if j["city"] else "")
        + (f"\n{j['url']}" if j["url"] else "") for j in ok)
    result = await notify(ctx, {"text": text})
    if result.startswith("ERROR"):
        return result
    if not result.startswith("Not sent"):
        now = db.clock.now()
        for j in ok:
            db.update("jobs", j["id"], pushed_at=now)
            log(db, j["id"], "pushed", result, ctx.run_id)
        ctx.bus.publish("jobs")
    return result + (" Not pushed: " + "; ".join(refused) if refused else "")


def summary(db) -> dict:
    by = {r["status"]: r["n"] for r in db.all("SELECT status, COUNT(*) n FROM jobs GROUP BY status")}
    return {"total": sum(by.values()), "by_status": by,
            "pushed": db.one("SELECT COUNT(*) n FROM jobs WHERE pushed_at IS NOT NULL")["n"]}
