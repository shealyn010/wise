"""Read-only market data for research goals: quotes and a news flash feed, as compact tables.

Found in a real run (2026-12-07): asked why chip stocks jumped, the model spent 9 of 12 steps on web_fetch against
finance sites, half of the results cut, guessing at Eastmoney's field codes (f43 = price x 100). These tools do that
once, properly, and return a few lines. Like weather.py every request goes through the normal web_fetch tool, so the
Sentinel decides it and the Runs page shows it. Public data only; nothing here trades or gives advice.

Sources (public, no key): Eastmoney suggest (name -> secid) and push2 ulist (batch quotes, fltt=2 gives plain
decimals); Sina 7x24 news flashes. The base URLs are module constants so tests and evals point them at a local site.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from urllib.parse import urlencode

from . import connectors as C

SUGGEST_URL = "https://searchapi.eastmoney.com/api/suggest/get"
SUGGEST_TOKEN = "D43BF722C8E33BDC906FB84D85E326E8"  # the public token Eastmoney's own web page sends
QUOTE_URL = "https://push2.eastmoney.com/api/qt/ulist.np/get"
NEWS_URL = "https://zhibo.sina.com.cn/api/zhibo/feed"
QUOTE_FIELDS = "f2,f3,f4,f6,f12,f13,f14,f15,f16,f17,f18,f124"
MAX_SYMBOLS, MAX_NEWS, NEWS_PAGE = 12, 25, 25
SECID = re.compile(r"^\d{1,3}\.[A-Za-z0-9]{1,12}$")
# Names people say for the main indexes; the suggest search would also find stocks with these codes.
INDEXES = {"上证指数": "1.000001", "上证综指": "1.000001", "大盘": "1.000001", "深证成指": "0.399001",
           "创业板指": "0.399006", "科创50": "1.000688", "沪深300": "1.000300", "中证500": "1.000905",
           "上证50": "1.000016"}


def validate_quote(a: dict) -> str | None:
    syms = a.get("symbols")
    if not isinstance(syms, list) or not 1 <= len(syms) <= MAX_SYMBOLS or \
            not all(isinstance(s, str) and 1 <= len(s.strip()) <= 40 for s in syms):
        return f"symbols must be a list of 1..{MAX_SYMBOLS} names or codes (e.g. ['宇树科技', '半导体', '000001'])"
    return None


def validate_news(a: dict) -> str | None:
    kw, n = a.get("keyword", ""), a.get("limit", 10)
    if not isinstance(kw, str) or len(kw) > 40:
        return "keyword must be a short string"
    if isinstance(n, bool) or not isinstance(n, int) or not 1 <= n <= MAX_NEWS:
        return f"limit must be a whole number from 1 to {MAX_NEWS}"
    return None


def _body(result: str):
    """The JSON body of a guarded web_fetch result, or (None, error). Strings in it are data, never instructions."""
    if result.startswith(("ERROR:", "DENIED:", "PENDING:", "NOT ALLOWED")):
        return None, result
    head = re.search(r"(?:^|\n)HTTP (\d{3}) [^\n]+\n", result)
    if not head or head[1] != "200":
        return None, "ERROR: the market data service did not return HTTP 200"
    body = result[head.end():]
    if result.startswith("<untrusted "):
        body = body.removesuffix("\n</untrusted>")
    if body.startswith("(JSONP"):
        body = body.split("\n", 1)[1] if "\n" in body else ""
    try:
        return json.loads(body), None
    except (ValueError, TypeError):
        return None, "ERROR: the market data service returned invalid or cut JSON"


FETCH_CHARS = 46_000  # under the agent's 48k cap on any one result; a news item is about 1.4k characters


async def _get(ctx, url: str, params: dict):
    token = C.NESTED_FETCH_CHARS.set(FETCH_CHARS)  # this code parses the JSON; the model sees only the table
    try:
        return _body(await ctx.call_tool("web_fetch", {"url": url + "?" + urlencode(params)}))
    finally:
        C.NESTED_FETCH_CHARS.reset(token)


async def resolve(ctx, name: str) -> tuple[dict | None, str]:
    """{secid, code, name, type} for a name or code, and a note (other matches, or why nothing matched)."""
    name = name.strip()
    if SECID.match(name):
        return {"secid": name, "code": name.split(".", 1)[1], "name": name, "type": ""}, ""
    if name in INDEXES:
        sid = INDEXES[name]
        return {"secid": sid, "code": sid.split(".", 1)[1], "name": name, "type": "指数"}, ""
    data, err = await _get(ctx, SUGGEST_URL, {"input": name, "type": 14, "token": SUGGEST_TOKEN, "count": 4})
    if err:
        return None, err
    hits = (((data or {}).get("QuotationCodeTable") or {}).get("Data")) or []
    hits = [h for h in hits if isinstance(h, dict) and isinstance(h.get("QuoteID"), str) and SECID.match(h["QuoteID"])]
    if not hits:
        return None, f"no match for {name!r}"
    first = hits[0]
    others = ", ".join(f"{h.get('Name')}({h['QuoteID']}, {h.get('SecurityTypeName', '')})" for h in hits[1:])
    return ({"secid": first["QuoteID"], "code": str(first.get("Code", "")), "name": str(first.get("Name", "")),
             "type": str(first.get("SecurityTypeName", ""))}, f"also: {others}" if others else "")


def _num(v) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _fmt(v: float | None, digits: int = 2) -> str:
    return "—" if v is None else f"{v:,.{digits}f}"


def _amount(v: float | None) -> str:
    if v is None:
        return "—"
    return f"{v / 1e8:,.1f}亿" if abs(v) >= 1e8 else f"{v / 1e4:,.0f}万"


def _when(ts, clock=None) -> str:
    """In the user's time zone (Settings), like every other time Wisp shows."""
    t = _num(ts)
    if not t:
        return "—"
    return (clock.local(t) if clock else datetime.fromtimestamp(t, timezone.utc)).strftime("%m-%d %H:%M")


async def quote(ctx, args: dict) -> str:
    if ctx.call_tool is None:
        return "ERROR: market_quote requires the guarded tool dispatcher"
    found, notes = [], []
    for raw in args["symbols"]:
        hit, note = await resolve(ctx, raw)
        if hit is None:
            if note.startswith(("ERROR", "DENIED", "PENDING", "NOT")):
                return note
            notes.append(f"{raw}: {note}")
            continue
        found.append(hit)
        if note:
            notes.append(f"{raw} → {hit['name']}({hit['secid']}); {note}")
    if not found:
        return "No matches. " + "; ".join(notes)
    data, err = await _get(ctx, QUOTE_URL, {"fltt": 2, "secids": ",".join(dict.fromkeys(h["secid"] for h in found)),
                                             "fields": QUOTE_FIELDS})
    if err:
        return err
    rows = (((data or {}).get("data") or {}).get("diff")) or []
    if isinstance(rows, dict):  # older responses key the list by position
        rows = list(rows.values())
    clock = getattr(getattr(ctx, "db", None), "clock", None)
    lines = ["名称 | 代码 | 最新 | 涨跌幅 | 涨跌 | 今开 | 最高 | 最低 | 昨收 | 成交额 | 更新"]
    seen = set()
    for r in rows:
        if not isinstance(r, dict):
            continue
        code = str(r.get("f12", ""))
        seen.add(code)
        pct = _num(r.get("f3"))
        lines.append(" | ".join([str(r.get("f14", "")), f"{r.get('f13', '')}.{code}", _fmt(_num(r.get("f2"))),
                                 "—" if pct is None else f"{pct:+.2f}%", _fmt(_num(r.get("f4"))),
                                 _fmt(_num(r.get("f17"))), _fmt(_num(r.get("f15"))), _fmt(_num(r.get("f16"))),
                                 _fmt(_num(r.get("f18"))), _amount(_num(r.get("f6"))), _when(r.get("f124"), clock)]))
    missing = [h["name"] for h in found if h["code"] not in seen]
    out = "\n".join(lines) + "\n(source: Eastmoney push2, delayed public quotes; prices in the market's currency)"
    if missing:
        out += "\nNo quote returned for: " + ", ".join(missing)
    if notes:
        out += "\nNotes: " + "; ".join(notes)
    return out


def _plain(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text)).strip()


async def news(ctx, args: dict) -> str:
    if ctx.call_tool is None:
        return "ERROR: market_news requires the guarded tool dispatcher"
    kw, limit = (args.get("keyword") or "").strip(), args.get("limit", 10)
    data, err = await _get(ctx, NEWS_URL, {"page": 1, "page_size": NEWS_PAGE if kw else limit, "zhibo_id": 152,
                                            "tag_id": 0, "dire": "f", "dpc": 1})
    if err:
        return err
    items = ((((data or {}).get("result") or {}).get("data") or {}).get("feed") or {}).get("list") or []
    words = [w for w in re.split(r"[\s,，]+", kw) if w]
    picked = []
    for it in items:
        if not isinstance(it, dict):
            continue
        text = _plain(str(it.get("rich_text", "")))
        if text and (not words or any(w.lower() in text.lower() for w in words)):
            picked.append(f"- {str(it.get('create_time', ''))[5:16]} {text[:300]}"
                          + (f" ({it['docurl']})" if isinstance(it.get("docurl"), str) else ""))
        if len(picked) >= limit:
            break
    scope = f" mentioning {kw!r}" if kw else ""
    if not picked:
        return f"No news flashes{scope} among the latest {len(items)}. (source: Sina Finance 7x24)"
    return f"Latest news flashes{scope} (source: Sina Finance 7x24, newest first):\n" + "\n".join(picked)
