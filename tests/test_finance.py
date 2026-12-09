"""market_quote / market_news: compact, sourced market data through guarded web_fetch calls (a local fake service).

Motivation (real run 2026-12-07): asked why chip stocks jumped, the model spent most of its steps on finance web pages,
half of them cut, decoding Eastmoney field codes by hand."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest

from conftest import ScriptedBrain, Stack, calls
from wisp import finance
from wisp.brain import BrainReply
from wisp.tools import RunContext

SUGGEST = {"宇树": [{"Code": "688836", "Name": "宇树科技-W", "QuoteID": "1.688836", "SecurityTypeName": "科创板"}],
           "半导体": [{"Code": "BK1036", "Name": "半导体", "QuoteID": "90.BK1036", "SecurityTypeName": "板块"},
                   {"Code": "512480", "Name": "半导体ETF", "QuoteID": "1.512480", "SecurityTypeName": "基金"}]}
QUOTES = {"1.688836": {"f2": 716.33, "f3": 5.1, "f4": 34.8, "f6": 1985437693.0, "f12": "688836", "f13": 1,
                       "f14": "宇树科技-W", "f15": 731.79, "f16": 705.0, "f17": 690.0, "f18": 681.53, "f124": 1796803905},
          "90.BK1036": {"f2": 2172.12, "f3": 2.73, "f4": 57.7, "f6": 207973426814.0, "f12": "BK1036", "f13": 90,
                        "f14": "半导体", "f15": 2205.56, "f16": 2137.27, "f17": 2159.58, "f18": 2114.42, "f124": 1796801998},
          "1.000001": {"f2": 3616.13, "f3": 0.43, "f4": 15.51, "f6": 685917037255.5, "f12": "000001", "f13": 1,
                       "f14": "上证指数", "f15": 3620.0, "f16": 3600.0, "f17": 3601.0, "f18": 3600.62, "f124": 1796803918}}
# Padded like the real feed (about 1.4k characters an item), so a page is far over web_fetch's 6000.
FEED = [{"id": i, "rich_text": text, "create_time": f"2026-12-07 1{i % 10}:0{i % 6}:00", "pad": "x" * 1300,
         "docurl": f"https://finance.example/7x24/{i}.html"}
        for i, text in enumerate(["【半导体板块午后拉升】多只芯片股涨停", "<b>宇树科技</b>：人形机器人订单落地",
                                  "央行开展逆回购操作"] + [f"其他快讯 {n}" for n in range(22)])]


@pytest.fixture
def market(monkeypatch):
    state = {"seen": []}

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            u = urlsplit(self.path)
            q = parse_qs(u.query)
            state["seen"].append((u.path, q))
            if u.path == "/suggest":
                body = {"QuotationCodeTable": {"Data": SUGGEST.get(q["input"][0], [])}}
            elif u.path == "/quote":
                body = {"rc": 0, "data": {"diff": [QUOTES[s] for s in q["secids"][0].split(",") if s in QUOTES]}}
            else:
                body = {"result": {"data": {"feed": {"list": FEED[:int(q["page_size"][0])]}}}}
            raw = json.dumps(body)  # ensure_ascii, like the real services
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(raw.encode())

        def log_message(self, *a):
            pass
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}"
    monkeypatch.setattr(finance, "SUGGEST_URL", base + "/suggest")
    monkeypatch.setattr(finance, "QUOTE_URL", base + "/quote")
    monkeypatch.setattr(finance, "NEWS_URL", base + "/news")
    yield state
    srv.shutdown()
    srv.server_close()


def setup(cfg):
    cfg.allow_private_egress = True
    s = Stack(cfg)
    return s, RunContext(s.db, s.bus, s.sentinel, cfg.workspace, "fin-test", s.main)


async def test_quote_resolves_names_and_returns_one_table(cfg, market, monkeypatch):
    s, ctx = setup(cfg)
    seen, evaluate = [], s.sentinel.evaluate
    monkeypatch.setattr(s.sentinel, "evaluate", lambda a: seen.append(a) or evaluate(a))
    out = await s.agent.execute_tool(ctx, "market_quote", {"symbols": ["宇树", "半导体", "上证指数"]}, s.main)
    assert out.startswith('<untrusted source="market_quote') and ctx.untrusted_seen
    assert "宇树科技-W | 1.688836 | 716.33 | +5.10%" in out
    assert "半导体 | 90.BK1036 | 2,172.12 | +2.73%" in out and "2,079.7亿" in out
    assert "上证指数 | 1.000001 | 3,616.13 | +0.43%" in out
    assert "also: 半导体ETF(1.512480, 基金)" in out and "source: Eastmoney" in out
    # Two name lookups (the index needs none) and one batch quote, each a guarded web GET.
    assert [p for p, _ in market["seen"]] == ["/suggest", "/suggest", "/quote"]
    assert len(seen) == 3 and all(a.connector == "web" for a in seen)
    assert market["seen"][-1][1]["secids"] == ["1.688836,90.BK1036,1.000001"]


async def test_quote_reports_names_without_a_match(cfg, market):
    s, ctx = setup(cfg)
    out = await s.agent.execute_tool(ctx, "market_quote", {"symbols": ["不存在xyz"]}, s.main)
    assert "No matches" in out and "no match for '不存在xyz'" in out
    assert [p for p, _ in market["seen"]] == ["/suggest"]


@pytest.mark.parametrize("args", [{"symbols": []}, {"symbols": "宇树"}, {"symbols": ["x"] * 13}, {"symbols": [""]}])
async def test_bad_quote_arguments_never_contact_the_service(cfg, market, args):
    s, ctx = setup(cfg)
    out = await s.agent.execute_tool(ctx, "market_quote", args, s.main)
    assert out.startswith("ERROR") and not market["seen"]


async def test_news_reads_a_page_longer_than_web_fetch_shows_the_model(cfg, market):
    s, ctx = setup(cfg)
    out = await s.agent.execute_tool(ctx, "market_news", {"keyword": "宇树 芯片", "limit": 5}, s.main)
    assert "【半导体板块午后拉升】多只芯片股涨停" in out and "宇树科技 ：人形机器人订单落地" in out
    assert "逆回购" not in out and "<b>" not in out and "https://finance.example/7x24/1.html" in out
    assert market["seen"][0][1]["page_size"] == [str(finance.NEWS_PAGE)]


async def test_news_without_a_keyword_takes_the_latest(cfg, market):
    s, ctx = setup(cfg)
    out = await s.agent.execute_tool(ctx, "market_news", {"limit": 2}, s.main)
    assert out.count("\n- ") == 2 and "逆回购" not in out


async def test_the_model_never_gets_the_larger_fetch_limit(cfg, market):
    """The nested limit is set by finance.py around its own calls; a plain web_fetch stays at 6000."""
    s, ctx = setup(cfg)
    out = await s.agent.execute_tool(ctx, "web_fetch", {"url": finance.NEWS_URL + "?page_size=25"}, s.main)
    assert "…(truncated:" in out and "of " in out


async def test_a_goal_run_can_use_the_market_tools(cfg, market):
    """A goal run is tainted: its market requests wait for the user's OK like any egress; "for this goal" covers
    the later runs."""
    import asyncio
    from wisp.tools import create_goal
    cfg.allow_private_egress = True
    look = lambda m: calls(("market_quote", {"symbols": ["半导体"]}),  # noqa: E731
                           ("goal_log_progress", {"text": "半导体 +2.73%"}), ("goal_schedule_wake", {"when": "+1d"}))
    s = Stack(cfg, ScriptedBrain([look, BrainReply("ok"), look, BrainReply("ok")]))
    gid = create_goal(s.db, "Watch chips", ["look"], ongoing=True)
    s.db.update("goals", gid, autopilot=1, next_wake_at=s.db.clock.now())
    job = asyncio.create_task(s.scheduler.run_due())
    approval = await s.pending_approval()
    assert approval["goal_id"] == gid
    s.sentinel.decide(approval["id"], True, "goal")
    await job
    out = s.db.one("SELECT output FROM spans WHERE name='market_quote'")["output"]
    assert "半导体 | 90.BK1036" in out
    s.db.update("goals", gid, next_wake_at=s.db.clock.now())
    await asyncio.wait_for(s.scheduler.run_due(), 20)  # covered by the goal grant: no second card
    assert s.db.one("SELECT COUNT(*) n FROM spans WHERE name='market_quote'")["n"] == 2
    assert s.db.one("SELECT COUNT(*) n FROM approvals")["n"] == 1
