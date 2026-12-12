"""web_search: a plain web search (Bing, reachable from mainland China) returning titles, links and snippets.

It goes out the same way web_fetch does: the request is an egress Action the Sentinel checks (so a run that has
read private data needs the user's OK before its query leaves the machine), and the results are outside content.
"""
from __future__ import annotations

import html
import re
from urllib.parse import urlencode

import httpx

SEARCH = "https://cn.bing.com/search"
MAX_RESULTS = 8
UA = "WispAgent/0.1 (+personal agent)"

_ITEM = re.compile(r'<li class="b_algo"(.*?)(?=<li class="b_algo"|</ol>|$)', re.S)
_TITLE = re.compile(r'<h2[^>]*>\s*<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', re.S)
_SNIPPET = re.compile(r'<p[^>]*>(.*?)</p>', re.S)
_TAG = re.compile(r"<[^>]+>")


def search_url(query: str) -> str:
    return SEARCH + "?" + urlencode({"q": query, "setlang": "zh-Hans"})


def _text(fragment: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(_TAG.sub("", fragment))).strip()


def parse(page: str, limit: int = MAX_RESULTS) -> list[dict]:
    out = []
    for block in _ITEM.findall(page):
        block = re.sub(r"<(script|style)\b.*?</\1>", "", block, flags=re.S)
        t = _TITLE.search(block)
        if not t or not t.group(1).startswith("http"):
            continue
        s = _SNIPPET.search(block)
        out.append({"title": _text(t.group(2))[:160], "url": html.unescape(t.group(1)),
                    "snippet": _text(s.group(1))[:300] if s else ""})
        if len(out) >= limit:
            break
    return out


def render(query: str, results: list[dict]) -> str:
    if not results:
        return f"No results for “{query}”."
    lines = [f"Search results for “{query}” (open one with web_fetch to read it):"]
    for i, r in enumerate(results, 1):
        lines.append(f"{i}. {r['title']}\n   {r['url']}" + (f"\n   {r['snippet']}" if r["snippet"] else ""))
    return "\n".join(lines)


async def search(query: str, limit: int = MAX_RESULTS) -> str:
    async with httpx.AsyncClient(timeout=20, follow_redirects=True, headers={"User-Agent": UA}) as client:
        resp = await client.get(search_url(query))
    if resp.status_code != 200:
        return f"Search failed: HTTP {resp.status_code}."
    return render(query, parse(resp.content.decode("utf-8", "replace"), limit))
