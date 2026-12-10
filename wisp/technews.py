"""Tech news from public RSS / Atom feeds, Chinese and international, as one list newest first.

Feeds probed from this machine on 2026-12-10: IT之家 (domestic), TechCrunch, The Verge, Ars Technica (international).
36kr and Cailianshe refuse plain clients, so they aren't used. Like finance.py every request goes through the normal
web_fetch tool (Sentinel, Runs page). The feeds are parsed with a few regular expressions rather than an XML parser:
the input is untrusted, only titles, links and dates are needed, and an item cut at the fetch limit is just skipped.
"""
from __future__ import annotations

import html
import re
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

from . import connectors as C

FEEDS = {"cn": [("IT之家", "https://www.ithome.com/rss/")],
         "global": [("TechCrunch", "https://techcrunch.com/feed/"), ("The Verge", "https://www.theverge.com/rss/index.xml"),
                    ("Ars Technica", "https://feeds.arstechnica.com/arstechnica/index")]}
MAX_ITEMS = 30
FETCH_CHARS = 46_000

_ITEM = re.compile(r"<(item|entry)\b[^>]*>(.*?)</\1>", re.S | re.I)


def validate(a: dict) -> str | None:
    region, kw, n = a.get("region", "all"), a.get("keyword", ""), a.get("limit", 12)
    if region not in ("cn", "global", "all"):
        return "region must be cn, global or all"
    if not isinstance(kw, str) or len(kw) > 40:
        return "keyword must be a short string"
    if isinstance(n, bool) or not isinstance(n, int) or not 1 <= n <= MAX_ITEMS:
        return f"limit must be a whole number from 1 to {MAX_ITEMS}"
    return None


def _field(block: str, *names: str) -> str:
    for name in names:
        m = re.search(rf"<{name}\b[^>]*>(.*?)</{name}>", block, re.S | re.I)
        if m:
            text = m.group(1).strip()
            text = re.sub(r"^<!\[CDATA\[(.*)\]\]>$", r"\1", text, flags=re.S)
            return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html.unescape(text))).strip()
    return ""


def _link(block: str) -> str:
    m = re.search(r"<link\b[^>]*\bhref=\"([^\"]+)\"", block, re.I)  # Atom
    link = m.group(1) if m else _field(block, "link")
    link = html.unescape(link).strip()
    return link if re.match(r"^https?://", link) else ""


def _when(block: str) -> datetime | None:
    raw = _field(block, "pubDate", "published", "updated", "dc:date")
    if not raw:
        return None
    try:
        t = parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        try:
            t = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def parse(body: str, source: str) -> list[dict]:
    items = []
    for m in _ITEM.finditer(body):
        block = m.group(2)
        title, link = _field(block, "title"), _link(block)
        if title and link:
            items.append({"source": source, "title": title[:200], "link": link[:500], "when": _when(block),
                          "summary": _field(block, "description", "summary")[:160]})
    return items


def _text(result: str) -> tuple[str | None, str | None]:
    if result.startswith(("ERROR:", "DENIED:", "PENDING:", "NOT ALLOWED")):
        return None, result
    head = re.search(r"(?:^|\n)HTTP (\d{3}) [^\n]+\n", result)
    if not head or head[1] != "200":
        return None, "ERROR: the feed did not return HTTP 200"
    body = result[head.end():]
    return (body.removesuffix("\n</untrusted>") if result.startswith("<untrusted ") else body), None


async def tech_news(ctx, args: dict) -> str:
    if ctx.call_tool is None:
        return "ERROR: tech_news requires the guarded tool dispatcher"
    region, limit = args.get("region", "all"), args.get("limit", 12)
    words = [w.lower() for w in re.split(r"[\s,，]+", (args.get("keyword") or "").strip()) if w]
    feeds = FEEDS["cn"] + FEEDS["global"] if region == "all" else FEEDS[region]
    items, failed = [], []
    for source, url in feeds:
        token = C.NESTED_FETCH_CHARS.set(FETCH_CHARS)
        try:
            body, err = _text(await ctx.call_tool("web_fetch", {"url": url}))
        finally:
            C.NESTED_FETCH_CHARS.reset(token)
        if err:
            if err.startswith(("DENIED", "PENDING", "NOT ALLOWED")):
                return err
            failed.append(source)
            continue
        items += parse(body, source)
    if words:
        items = [i for i in items if any(w in (i["title"] + " " + i["summary"]).lower() for w in words)]
    floor = datetime.min.replace(tzinfo=timezone.utc)
    items.sort(key=lambda i: i["when"] or floor, reverse=True)
    if region == "all":
        # IT之家 posts several times an hour: newest-first alone would be all domestic. Half each, then by time.
        cn = {s for s, _ in FEEDS["cn"]}
        home = [i for i in items if i["source"] in cn]
        away = [i for i in items if i["source"] not in cn]
        half = (limit + 1) // 2
        take_home = min(len(home), max(half, limit - len(away)))
        items = sorted(home[:take_home] + away[:limit - take_home], key=lambda i: i["when"] or floor, reverse=True)
    clock = getattr(getattr(ctx, "db", None), "clock", None)
    lines = []
    for i in items[:limit]:
        when = (clock.local(i["when"].timestamp()) if clock else i["when"]).strftime("%m-%d %H:%M") if i["when"] else "—"
        lines.append(f"- {when} [{i['source']}] {i['title']} ({i['link']})")
    scope = f" mentioning {args.get('keyword')!r}" if words else ""
    tail = f"\n(could not read: {', '.join(failed)})" if failed else ""
    names = ", ".join(s for s, _ in feeds)
    if not lines:
        return f"No tech news{scope} in the latest feeds ({names}).{tail}"
    return f"Tech news{scope}, newest first (sources: {names}):\n" + "\n".join(lines) + tail
