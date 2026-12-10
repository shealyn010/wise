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
from datetime import datetime, timedelta, timezone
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
    source = "Eastmoney push2"
    if err and not _stop(err):
        rows, backup_err = await tencent_quotes(ctx, found)
        if backup_err:
            return err
        data, source = {"data": {"diff": rows}}, "Tencent qt.gtimg.cn (Eastmoney did not answer)"
    elif err:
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
    out = "\n".join(lines) + f"\n(source: {source}, delayed public quotes; prices in the market's currency)"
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


# ---- K lines, sentiment, "why did it move" (added 2026-12-10) ------------------------------------------------------
# Sources probed from this machine on 2026-12-10: Eastmoney push2his (K lines, daily fund flow, A-shares and US),
# push2ex limit-up / broken-board / limit-down pools, push2 clist (board ranking with its leading stock); Tonghuashun
# (10jqka) hot-stock list (with a one-line reason per stock) and its limit-up pool (with the theme each limit-up
# rode, and the day's sealed rate). Cailianshe and 36kr refuse plain clients, so they aren't used.
KLINE_URL = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
FFLOW_URL = "https://push2his.eastmoney.com/api/qt/stock/fflow/daykline/get"
POOL_URL = "https://push2ex.eastmoney.com/getTopic{}Pool"  # ZT limit-up, ZB broke its limit-up, DT limit-down
POOL_TOKEN = "7eea3edcaed734bea9cbfc24409ed989"  # the public token Eastmoney's own page sends
BOARDS_URL = "https://push2.eastmoney.com/api/qt/clist/get"
THS_HOT_URL = "https://dq.10jqka.com.cn/fuyao/hot_list_data/out/hot_list/v1/stock"
THS_LIMIT_URL = "https://data.10jqka.com.cn/dataapi/limit_up/limit_up_pool"
PERIODS = {"day": 101, "week": 102, "month": 103, "60m": 60, "30m": 30, "15m": 15, "5m": 5}
MAX_BARS = 120
NOTE = "仅供参考，不构成投资建议；数据为公开延时数据。"


TENCENT_QUOTE_URL = "https://qt.gtimg.cn/"
TENCENT_KLINE_URL = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"


def tencent_code(secid: str) -> str | None:
    """Eastmoney secid -> Tencent code, for Shanghai / Shenzhen / Beijing listings (not boards, not US)."""
    market, _, code = secid.partition(".")
    if not code.isdigit():
        return None
    if market == "1":
        return "sh" + code
    if market == "0":
        return ("bj" if code.startswith(("4", "8", "92")) else "sz") + code
    return None


async def tencent_quotes(ctx, found: list[dict]):
    """Eastmoney-shaped rows (f2 price, f3 change %, ...) from Tencent's quote text, or (None, error)."""
    codes = {tencent_code(h["secid"]): h for h in found}
    codes.pop(None, None)
    if not codes:
        return None, "no Tencent code"
    token = C.NESTED_FETCH_CHARS.set(FETCH_CHARS)
    try:
        result = await ctx.call_tool("web_fetch", {"url": TENCENT_QUOTE_URL + "?" + urlencode({"q": ",".join(codes)})})
    finally:
        C.NESTED_FETCH_CHARS.reset(token)
    head = re.search(r"(?:^|\n)HTTP (\d{3}) [^\n]+\n", result)
    if result.startswith(("ERROR:", "DENIED:", "PENDING:", "NOT ALLOWED")) or not head or head[1] != "200":
        return None, result
    rows = []
    for code, body in re.findall(r"v_([a-z]{2}\d+)=\"([^\"]*)\"", result):
        f = body.split("~")
        if code not in codes or len(f) < 38:
            continue
        num = lambda i: _num(float(f[i])) if f[i] not in ("", "-") else None  # noqa: E731
        when = f[30] if len(f[30]) == 14 and f[30].isdigit() else ""
        ts = datetime.strptime(when, "%Y%m%d%H%M%S").replace(tzinfo=timezone(timedelta(hours=8))).timestamp() \
            if when else None
        amount = num(37)
        hit = codes[code]
        rows.append({"f2": num(3), "f3": num(32), "f4": num(31), "f6": amount * 1e4 if amount is not None else None,
                     "f12": hit["code"], "f13": hit["secid"].split(".", 1)[0], "f14": f[1] or hit["name"],
                     "f15": num(33), "f16": num(34), "f17": num(5), "f18": num(4), "f124": ts})
    return (rows, None) if rows else (None, "no Tencent quote")


def validate_kline(a: dict) -> str | None:
    s, p, n = a.get("symbol"), a.get("period", "day"), a.get("count", 30)
    if not isinstance(s, str) or not 1 <= len(s.strip()) <= 40:
        return "symbol must be one name or code (e.g. '宇树科技', '600519', 'NVDA')"
    if p not in PERIODS:
        return "period must be one of " + ", ".join(PERIODS)
    if isinstance(n, bool) or not isinstance(n, int) or not 5 <= n <= MAX_BARS:
        return f"count must be a whole number from 5 to {MAX_BARS}"
    return None


def validate_symbol(a: dict) -> str | None:
    s = a.get("symbol")
    return None if isinstance(s, str) and 1 <= len(s.strip()) <= 40 else "symbol must be one name or code"


def _stop(err: str) -> bool:
    """Waiting for the user's OK or refused: the whole tool stops there instead of reporting a partial result."""
    return err.startswith(("DENIED", "PENDING", "NOT ALLOWED"))


def _bars(data) -> list[dict]:
    out = []
    for line in (((data or {}).get("data") or {}).get("klines")) or []:
        f = str(line).split(",")
        if len(f) < 11:
            continue
        try:
            o, c, h, lo, vol, amt, amp, pct, chg, turn = (float(x) if x not in ("", "-") else None for x in f[1:11])
        except ValueError:
            continue
        out.append({"date": f[0], "open": o, "close": c, "high": h, "low": lo, "volume": vol, "amount": amt,
                    "pct": pct, "turnover": turn})
    return out


async def _kline(ctx, secid: str, period: str, count: int):
    """(bars, error, source). Eastmoney first; Tencent for day / week / month bars of A-shares and indexes when
    Eastmoney's server doesn't answer (it dropped every connection from this machine for a while on 2026-12-10)."""
    data, err = await _get(ctx, KLINE_URL, {"secid": secid, "klt": PERIODS[period], "fqt": 1, "lmt": count,
                                             "end": "20500101", "fields1": "f1,f2,f3",
                                             "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61"})
    if not err:
        return _bars(data), None, "Eastmoney push2his"
    code = tencent_code(secid)
    if _stop(err) or not code or period not in ("day", "week", "month"):
        return None, err, ""
    data, err2 = await _get(ctx, TENCENT_KLINE_URL, {"param": f"{code},{period},,,{count + 1},qfq"})
    if err2:
        return None, err, ""
    d = (((data or {}).get("data") or {}).get(code)) or {}
    raw = d.get("qfq" + period) or d.get(period) or [] if isinstance(d, dict) else []
    bars, prev = [], None
    for row in raw:
        try:
            date, o, c, h, lo, vol = row[0], *(float(x) for x in row[1:6])
        except (TypeError, ValueError, IndexError):
            continue
        bars.append({"date": date, "open": o, "close": c, "high": h, "low": lo, "volume": vol, "amount": None,
                     "pct": (c / prev - 1) * 100 if prev else None, "turnover": None})
        prev = c
    return bars[-count:], None, "Tencent web.ifzq.gtimg.cn (Eastmoney did not answer; no turnover or amount)"


def _ma(closes: list[float], n: int) -> str:
    return _fmt(sum(closes[-n:]) / n) if len(closes) >= n else "—"


def intraday(bars: list[dict], period: str) -> bool:
    """The last daily bar is today's and the A-share session hasn't closed: its volume is only part of a day."""
    now = datetime.now(timezone(timedelta(hours=8)))
    return period == "day" and bool(bars) and bars[-1]["date"] == now.strftime("%Y-%m-%d")         and now.strftime("%H%M") < "1505"


def kline_summary(bars: list[dict], live: bool = False) -> str:
    """The few numbers people look at on a chart, computed rather than eyeballed. live: the last bar is still
    trading, so its volume isn't compared with whole days (a morning always looks like shrinking volume)."""
    closes = [b["close"] for b in bars if b["close"] is not None]
    if len(closes) < 2:
        return "数据不足"
    highs = [b["high"] for b in bars if b["high"] is not None]
    lows = [b["low"] for b in bars if b["low"] is not None]
    vols = [b["volume"] for b in bars if b["volume"]]
    streak, sign = 0, 0
    for b in reversed(bars):
        s = (b["pct"] or 0) > 0 and 1 or (b["pct"] or 0) < 0 and -1 or 0
        if s == 0 or (sign and s != sign):
            break
        sign, streak = s, streak + 1
    base = vols[-21:-1] if len(vols) > 1 else []
    ratio = vols[-1] / (sum(base) / len(base)) if base and sum(base) else None
    big = max(bars, key=lambda b: abs(b["pct"] or 0))
    parts = [f"区间 {bars[0]['date']} → {bars[-1]['date']}：收盘 {_fmt(closes[0])} → {_fmt(closes[-1])}"
             f"（{(closes[-1] / closes[0] - 1) * 100:+.2f}%），最高 {_fmt(max(highs))}，最低 {_fmt(min(lows))}",
             f"MA5 {_ma(closes, 5)} / MA10 {_ma(closes, 10)} / MA20 {_ma(closes, 20)}；最新收盘"
             + ("在 MA20 之上" if len(closes) >= 20 and closes[-1] > sum(closes[-20:]) / 20 else
                "在 MA20 之下" if len(closes) >= 20 else "（不足 20 根，无 MA20）"),
             (f"连涨 {streak} 根" if sign > 0 else f"连跌 {streak} 根" if sign < 0 else "最新一根平盘")
             + ("；最新一根是今天盘中数据，未收盘，不比较成交量" if live else
                f"；最新成交量是前 {len(base)} 根均量的 {ratio:.1f} 倍" + ("（明显放量）" if ratio >= 2 else
                "（缩量）" if ratio <= 0.6 else "") if ratio else ""),
             f"区间单根最大波动：{big['date']} {big['pct']:+.2f}%" if big["pct"] is not None else ""]
    return "\n".join(p for p in parts if p)


async def kline(ctx, args: dict) -> str:
    if ctx.call_tool is None:
        return "ERROR: market_kline requires the guarded tool dispatcher"
    hit, note = await resolve(ctx, args["symbol"])
    if hit is None:
        return note if note.startswith(("ERROR", "DENIED", "PENDING", "NOT")) else f"No match. {args['symbol']}: {note}"
    period, count = args.get("period", "day"), args.get("count", 30)
    bars, err, source = await _kline(ctx, hit["secid"], period, count)
    if err:
        return err
    if not bars:
        return f"No K-line data for {hit['name']}({hit['secid']})."
    lines = [f"{hit['name']}（{hit['secid']}）{period} K 线，最近 {len(bars)} 根（前复权）",
             kline_summary(bars, intraday(bars, period)), "",
             "日期 | 开 | 收 | 高 | 低 | 涨跌幅 | 成交额 | 换手"]
    for b in bars:
        lines.append(" | ".join([b["date"], _fmt(b["open"]), _fmt(b["close"]), _fmt(b["high"]), _fmt(b["low"]),
                                 "—" if b["pct"] is None else f"{b['pct']:+.2f}%", _amount(b["amount"]),
                                 "—" if b["turnover"] is None else f"{b['turnover']:.2f}%"]))
    out = "\n".join(lines) + f"\n(source: {source}. {NOTE})"
    return out + (f"\nNote: {note}" if note else "")


def _beijing_date() -> str:
    # A fixed +8: China has no daylight saving, and Windows may have no tz database (no tzdata package).
    from datetime import timedelta
    return datetime.now(timezone(timedelta(hours=8))).strftime("%Y%m%d")


async def _pool(ctx, kind: str, size: int, sort: str):
    data, err = await _get(ctx, POOL_URL.format(kind), {"ut": POOL_TOKEN, "dpt": "wz.ztzt", "Pageindex": 0,
                                                         "pagesize": size, "sort": sort, "date": _beijing_date()})
    if err:
        return None, err
    d = (data or {}).get("data") or {}
    return {"count": _num(d.get("tc")), "date": str(d.get("qdate", "")),
            "pool": [p for p in d.get("pool") or [] if isinstance(p, dict)]}, None


async def _boards(ctx, fs: str, size: int, ascending: bool):
    data, err = await _get(ctx, BOARDS_URL, {"pn": 1, "pz": size, "po": 0 if ascending else 1, "np": 1, "fltt": 2,
                                              "fid": "f3", "fs": fs, "fields": "f12,f14,f3,f62,f128,f136"})
    if err:
        return None, err
    rows = (((data or {}).get("data") or {}).get("diff")) or []
    return [r for r in (rows.values() if isinstance(rows, dict) else rows) if isinstance(r, dict)], None


def _board_line(r: dict) -> str:
    lead = f"，领涨 {r.get('f128')} {_num(r.get('f136')) or 0:+.2f}%" if r.get("f128") not in (None, "-", "") else ""
    flow = _num(r.get("f62"))
    return f"{r.get('f14', '')} {_num(r.get('f3')) or 0:+.2f}%" + (f"，主力净流入 {_amount(flow)}" if flow else "") + lead


def _hhmm(v) -> str:
    s = str(v or "").split(".")[0]
    return f"{s[:-4]}:{s[-4:-2]}" if s.isdigit() and len(s) >= 5 else "—"


async def sentiment(ctx, args: dict) -> str:
    """A-share market mood in one page: breadth, limit-up / broken / limit-down counts, the tallest limit-up streak,
    the leading boards and the themes the limit-ups rode, and Tonghuashun's hot list. Every part is optional: a
    source that fails is named and the rest still shows."""
    if ctx.call_tool is None:
        return "ERROR: market_sentiment requires the guarded tool dispatcher"
    out, failed = [], []

    data, err = await _get(ctx, QUOTE_URL, {"fltt": 2, "secids": "1.000001,0.399001,0.399006",
                                             "fields": "f12,f14,f2,f3,f6,f104,f105,f106"})
    if err and _stop(err):
        return err
    rows = [r for r in ((((data or {}).get("data") or {}).get("diff")) or []) if isinstance(r, dict)]
    if rows:
        up = sum(_num(r.get("f104")) or 0 for r in rows if r.get("f12") in ("000001", "399001"))
        down = sum(_num(r.get("f105")) or 0 for r in rows if r.get("f12") in ("000001", "399001"))
        flat = sum(_num(r.get("f106")) or 0 for r in rows if r.get("f12") in ("000001", "399001"))
        amount = sum(_num(r.get("f6")) or 0 for r in rows if r.get("f12") in ("000001", "399001"))
        idx = "，".join(f"{r.get('f14')} {_fmt(_num(r.get('f2')))}（{_num(r.get('f3')) or 0:+.2f}%）" for r in rows)
        out.append(f"## 大盘\n{idx}\n沪深两市：上涨 {up:.0f} 家，下跌 {down:.0f} 家，平盘 {flat:.0f} 家"
                   + (f"（涨跌比 {up / down:.2f}）" if down else "") + f"；成交额 {_amount(amount)}")
    else:
        failed.append("大盘与涨跌家数")

    zt, err = await _pool(ctx, "ZT", 8, "lbc:desc")
    if err and _stop(err):
        return err
    zb, err2 = await _pool(ctx, "ZB", 1, "fbt:asc")
    if err2 and _stop(err2):
        return err2
    dt, err3 = await _pool(ctx, "DT", 1, "fund:asc")
    if err3 and _stop(err3):
        return err3
    if zt and zt["count"] is not None:
        n_zt, n_zb, n_dt = zt["count"], (zb or {}).get("count"), (dt or {}).get("count")
        rate = f"，炸板率 {n_zb / (n_zt + n_zb) * 100:.0f}%" if n_zb is not None and n_zt + n_zb else ""
        lines = [f"## 涨停情绪（{zt['date'] or '最新交易日'}，东方财富）",
                 f"涨停 {n_zt:.0f} 家，炸板 {'—' if n_zb is None else f'{n_zb:.0f}'} 家，跌停 "
                 f"{'—' if n_dt is None else f'{n_dt:.0f}'} 家{rate}"]
        top = [p for p in zt["pool"] if _num(p.get("lbc"))]
        if top:
            lines.append(f"最高连板 {top[0]['lbc']} 板：" + "；".join(
                f"{p.get('n')}({p.get('c')}) {p.get('lbc')}连板 {p.get('hybk', '')} 首封 {_hhmm(p.get('fbt'))}"
                + (f" 炸板{p['zbc']}次" if p.get("zbc") else "") for p in top[:6]))
        out.append("\n".join(lines))
    else:
        failed.append("涨停/炸板/跌停池")

    ths, err = await _get(ctx, THS_LIMIT_URL, {"page": 1, "limit": 25, "field": "199112,10,9001,330323,330324,330325,"
                                                "9002,330329,133971,133970,1968584,3475914,9003,9004",
                                                "filter": "HS,GEM2STAR", "order_field": "330324", "order_type": 0,
                                                "date": _beijing_date()})
    if err and _stop(err):
        return err
    d = (ths or {}).get("data") or {}
    if isinstance(d, dict) and (d.get("limit_up_count") or d.get("info")):
        lines = ["## 涨停题材（同花顺）"]
        lc, dc = d.get("limit_up_count") or {}, d.get("limit_down_count") or {}
        for label, part in (("今日", "today"), ("昨日", "yesterday")):
            u, w = (lc.get(part) or {}), (dc.get(part) or {})
            if u:
                lines.append(f"{label}：涨停 {u.get('num')} 家（封板率 {(_num(u.get('rate')) or 0) * 100:.0f}%，"
                             f"开板 {u.get('open_num')} 家），跌停 {w.get('num', '—')} 家")
        themes: dict[str, int] = {}
        for it in d.get("info") or []:
            for t in re.split(r"[+＋]", str((it or {}).get("reason_type") or "")):
                if t.strip():
                    themes[t.strip()] = themes.get(t.strip(), 0) + 1
        if themes:
            lines.append("涨停股集中的题材（按出现次数）：" + "，".join(
                f"{t}×{n}" for t, n in sorted(themes.items(), key=lambda x: -x[1])[:10]))
        out.append("\n".join(lines))
    else:
        failed.append("同花顺涨停题材")

    boards = []
    for title, fs, asc in (("行业涨幅前 5", "m:90+t:2", False), ("概念涨幅前 5", "m:90+t:3", False),
                           ("行业跌幅前 3", "m:90+t:2", True)):
        rows, err = await _boards(ctx, fs, 3 if asc else 5, asc)
        if err and _stop(err):
            return err
        if rows:
            boards.append(f"{title}：" + "；".join(_board_line(r) for r in rows))
    if boards:
        out.append("## 板块（东方财富）\n" + "\n".join(boards))
    else:
        failed.append("板块排行")

    hot, err = await _get(ctx, THS_HOT_URL, {"stock_type": "a", "type": "hour", "list_type": "normal"})
    if err and _stop(err):
        return err
    stocks = (((hot or {}).get("data") or {}).get("stock_list")) or []
    if stocks:
        lines = ["## 同花顺热股榜前 10（一小时）"]
        for s in stocks[:10]:
            if not isinstance(s, dict):
                continue
            tag = (s.get("tag") or {}) if isinstance(s.get("tag"), dict) else {}
            concepts = "、".join(str(c) for c in (tag.get("concept_tag") or [])[:3])
            lines.append(f"{s.get('order')}. {s.get('name')}({s.get('code')}) {_num(s.get('rise_and_fall')) or 0:+.2f}%"
                         + (f" {tag['popularity_tag']}" if tag.get("popularity_tag") else "")
                         + (f" ｜{s['analyse_title']}" if s.get("analyse_title") else "")
                         + (f" ｜{concepts}" if concepts else ""))
        out.append("\n".join(lines))
    else:
        failed.append("同花顺热股榜")

    if not out:
        return "ERROR: none of the market sentiment sources answered (" + "、".join(failed) + ")"
    tail = f"\n\n（获取失败：{'、'.join(failed)}）" if failed else ""
    return "\n\n".join(out) + tail + f"\n(source: Eastmoney, Tonghuashun 10jqka. {NOTE})"


async def explain(ctx, args: dict) -> str:
    """The material for "why did this stock move": quote, the last 20 days, five days of fund flow, whether it is in
    today's limit-up pool (streak, first seal time, how often it broke), Tonghuashun's hot-list reason, and news
    flashes naming it. Facts only; the model draws the conclusion and says how sure it is."""
    if ctx.call_tool is None:
        return "ERROR: market_explain requires the guarded tool dispatcher"
    hit, note = await resolve(ctx, args["symbol"])
    if hit is None:
        return note if note.startswith(("ERROR", "DENIED", "PENDING", "NOT")) else f"No match. {args['symbol']}: {note}"
    a_share = hit["secid"].split(".", 1)[0] in ("0", "1")
    first = await quote(ctx, {"symbols": [hit["secid"]]})
    if _stop(first):
        return first
    parts = [f"{hit['name']}（{hit['secid']}）\n" + (first if not first.startswith("ERROR") else f"（行情获取失败：{first[7:]}）")]
    bars, err, _ = await _kline(ctx, hit["secid"], "day", 21)
    if err and _stop(err):
        return err
    parts.append("## 近 20 个交易日\n" + (kline_summary(bars, intraday(bars, "day")) if bars else "（K 线获取失败）"))
    if a_share:
        data, err = await _get(ctx, FFLOW_URL, {"secid": hit["secid"], "lmt": 5, "fields1": "f1,f2,f3",
                                                 "fields2": "f51,f52,f53,f54,f55,f56,f57"})
        if err and _stop(err):
            return err
        flows = (((data or {}).get("data") or {}).get("klines")) or []
        if flows:
            lines = ["## 近 5 日资金流向（主力 = 超大单 + 大单）", "日期 | 主力净流入 | 超大单 | 大单 | 中单 | 小单"]
            for line in flows:
                f = str(line).split(",")
                if len(f) >= 6:
                    v = [_num(float(x)) if x not in ("", "-") else None for x in f[1:6]]
                    lines.append(" | ".join([f[0], _amount(v[0]), _amount(v[4]), _amount(v[3]), _amount(v[2]),
                                             _amount(v[1])]))
            parts.append("\n".join(lines))
        zt, err = await _pool(ctx, "ZT", 100, "fbt:asc")
        if err and _stop(err):
            return err
        mine = next((p for p in (zt or {}).get("pool", []) if str(p.get("c")) == hit["code"]), None)
        if mine:
            stat = mine.get("zttj") or {}
            parts.append(f"## 今日涨停\n{mine.get('lbc')} 连板，首次封板 {_hhmm(mine.get('fbt'))}，最后封板 "
                         f"{_hhmm(mine.get('lbt'))}，炸板 {mine.get('zbc', 0)} 次，所属行业 {mine.get('hybk', '—')}，"
                         f"封板资金 {_amount(_num(mine.get('fund')))}"
                         + (f"；近 {stat.get('days')} 天 {stat.get('ct')} 次涨停" if stat.get("days") else ""))
        elif zt is not None:
            parts.append(f"## 今日涨停\n不在今日（{zt['date'] or '最新交易日'}）涨停池中。")
        hot, err = await _get(ctx, THS_HOT_URL, {"stock_type": "a", "type": "hour", "list_type": "normal"})
        if err and _stop(err):
            return err
        entry = next((s for s in (((hot or {}).get("data") or {}).get("stock_list")) or []
                      if isinstance(s, dict) and str(s.get("code")) == hit["code"]), None)
        if entry:
            analyse = re.sub(r"\n{2,}", "\n", str(entry.get("analyse") or "")).strip()[:600]
            parts.append(f"## 同花顺热股榜\n第 {entry.get('order')} 名：{entry.get('analyse_title', '')}\n{analyse}")
        elif hot is not None:
            parts.append("## 同花顺热股榜\n不在当前热股榜前 100。")
    short = re.sub(r"[-－]?[A-Z]{1,2}$|^\*?ST", "", hit["name"]).strip() or hit["name"]
    flashes = await news(ctx, {"keyword": short, "limit": 8})
    if _stop(flashes):
        return flashes
    parts.append("## 相关快讯\n" + flashes)
    out = "\n\n".join(parts) + f"\n\n(materials for an explanation; say which facts support it and how sure you are. {NOTE})"
    return out + (f"\nNote: {note}" if note else "")
