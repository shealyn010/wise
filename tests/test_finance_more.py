"""market_kline / market_sentiment / market_explain / tech_news against a local fake of each source (no network).
Field shapes copied from real responses probed on 2026-12-10."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest

from conftest import Stack
from wisp import finance, technews
from wisp.tools import RunContext

SUGGEST = {"宇树": [{"Code": "688836", "Name": "宇树科技-W", "QuoteID": "1.688836", "SecurityTypeName": "科创板"}],
           "英伟达": [{"Code": "NVDA", "Name": "英伟达", "QuoteID": "105.NVDA", "SecurityTypeName": "美股"}]}
QUOTES = {"1.688836": {"f2": 716.33, "f3": 10.0, "f4": 65.1, "f6": 1985437693.0, "f12": "688836", "f13": 1,
                       "f14": "宇树科技-W", "f15": 716.33, "f16": 650.0, "f17": 652.0, "f18": 651.21, "f124": 1796803905},
          "1.000001": {"f2": 3673.08, "f3": 1.05, "f6": 519951153428.8, "f12": "000001", "f14": "上证指数",
                       "f104": 2091, "f105": 217, "f106": 50},
          "0.399001": {"f2": 10917.48, "f3": 1.4, "f6": 700000000000.0, "f12": "399001", "f14": "深证成指",
                       "f104": 2600, "f105": 300, "f106": 80},
          "0.399006": {"f2": 2290.1, "f3": 2.1, "f6": 300000000000.0, "f12": "399006", "f14": "创业板指",
                       "f104": 1100, "f105": 120, "f106": 20}}


def bars(n, start=100.0):
    out, close = [], start
    for i in range(n):
        pct = 1.0 if i >= n - 3 else -0.5
        new = round(close * (1 + pct / 100), 2)
        vol = 900000 if i == n - 1 else 300000
        out.append(f"2026-11-{i + 1:02d},{close},{new},{max(close, new) + 1},{min(close, new) - 1},{vol},"
                   f"{vol * new},{2.1},{pct},{round(new - close, 2)},{3.5}")
        close = new
    return out


FFLOW = ["2026-12-04,150000000.0,-60000000.0,-90000000.0,50000000.0,100000000.0,8.1",
         "2026-12-05,-20000000.0,10000000.0,10000000.0,-5000000.0,-15000000.0,-1.2"]
ZT = [{"c": "688836", "m": 1, "n": "宇树科技-W", "p": 716330, "lbc": 2, "fbt": 93112, "lbt": 101503, "zbc": 1,
       "hybk": "机器人", "fund": 420000000.0, "zttj": {"days": 3, "ct": 2}},
      {"c": "000721", "m": 0, "n": "西安饮食", "lbc": 4, "fbt": 93000, "zbc": 0, "hybk": "酒店餐饮"}]
HOT = [{"code": "688836", "name": "宇树科技-W", "order": 1, "rise_and_fall": 10.0, "analyse_title": "人形机器人+订单落地",
        "analyse": "1、公司公告获得人形机器人大额订单。\n\n2、机构上调评级。", "tag": {"concept_tag": ["人形机器人", "AI"],
                                                                 "popularity_tag": "2连板"}},
       {"code": "002685", "name": "华东重机", "order": 2, "rise_and_fall": 10.0, "analyse_title": "GPU芯片",
        "analyse": "x", "tag": {"concept_tag": ["国产芯片"]}}]
THS_LIMIT = {"limit_up_count": {"today": {"num": 45, "history_num": 65, "rate": 0.69, "open_num": 20},
                                "yesterday": {"num": 53, "rate": 0.72, "open_num": 21}},
             "limit_down_count": {"today": {"num": 1}, "yesterday": {"num": 7}},
             "info": [{"code": "688836", "reason_type": "人形机器人+AI应用"}, {"code": "603357", "reason_type": "AI应用+算力"},
                      {"code": "000721", "reason_type": "消费"}]}
BOARDS = [{"f12": "BK1599", "f14": "医疗服务", "f3": 8.04, "f62": 82174228.0, "f128": "某医疗", "f136": 20.0}]
FEED = [{"rich_text": "宇树科技：人形机器人订单落地", "create_time": "2026-12-10 10:01:00", "docurl": "https://f.example/1"},
        {"rich_text": "央行开展逆回购操作", "create_time": "2026-12-10 09:30:00"}]
ITHOME = """<rss version="2.0"><channel><title>IT之家</title>
<item><title>国产 GPU 芯片发布</title><link>https://www.ithome.com/0/1.htm</link>
<pubDate>Thu, 10 Dec 2026 03:00:00 GMT</pubDate><description><![CDATA[<p>某公司发布新 GPU</p>]]></description></item>
<item><title>手机新品 &amp; 配件</title><link>https://www.ithome.com/0/2.htm</link>
<pubDate>Thu, 10 Dec 2026 01:00:00 GMT</pubDate></item>
<item><title>被截断的条目</title><link>https://www.ithome.com/0/3.htm"""
VERGE = """<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">
<entry><title type="html">Nvidia ships a new AI chip</title><link rel="alternate" href="https://www.theverge.com/a"/>
<updated>2026-12-10T02:00:00Z</updated><summary>chips</summary></entry>
<entry><title>javascript link</title><link href="javascript:alert(1)"/><updated>2026-12-10T04:00:00Z</updated></entry>
</feed>"""


@pytest.fixture
def market(monkeypatch):
    state = {"seen": [], "fail": set()}

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            u = urlsplit(self.path)
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            state["seen"].append((u.path, q))
            if u.path in state["fail"]:
                self.send_response(503)
                self.end_headers()
                return
            ctype, body, body_bytes = "application/json", None, b""
            if u.path == "/suggest":
                body = {"QuotationCodeTable": {"Data": SUGGEST.get(q["input"], [])}}
            elif u.path == "/quote":
                body = {"data": {"diff": [QUOTES[s] for s in q["secids"].split(",") if s in QUOTES]}}
            elif u.path == "/kline":
                body = {"data": {"name": "x", "klines": bars(int(q["lmt"]))}}
            elif u.path == "/fflow":
                body = {"data": {"klines": FFLOW}}
            elif u.path.startswith("/pool/"):
                kind = u.path.rsplit("/", 1)[1]
                pool = {"ZT": ZT, "ZB": [{}] * 3, "DT": [{}]}[kind]
                if q.get("sort") == "lbc:desc":
                    pool = sorted(pool, key=lambda p: -p.get("lbc", 0))
                body = {"data": {"tc": {"ZT": 57, "ZB": 22, "DT": 7}[kind], "qdate": 20261210,
                                 "pool": pool[:int(q["pagesize"])]}}
            elif u.path == "/boards":
                body = {"data": {"diff": BOARDS}}
            elif u.path == "/thshot":
                body = {"status_code": 0, "data": {"stock_list": HOT}}
            elif u.path == "/thslimit":
                body = {"status_code": 0, "data": THS_LIMIT}
            elif u.path == "/tq":  # Tencent quote text, GBK like the real one
                ctype, raw = "text/plain", None
                body_bytes = ('v_sh688836="1~宇树科技-W~688836~728.00~716.33~725.40' + "~0" * 24 + '~20261210113824~11.67~1.63'
                              '~742.89~711.27~728.00/1638090/1186822384~1638090~118682~5.44";\n').encode("gbk")
            elif u.path == "/tk":
                body = {"code": 0, "data": {"sh688836": {"day": [["2026-12-0%d" % d, "700", str(700 + d), "720", "690", "1000"]
                                                                for d in range(1, 8)]}}}
            elif u.path == "/news":
                body = {"result": {"data": {"feed": {"list": FEED}}}}
            elif u.path == "/ithome":
                ctype, raw = "application/rss+xml", ITHOME
            elif u.path == "/verge":
                ctype, raw = "application/atom+xml", VERGE
            else:
                ctype, raw = "text/plain", ""
            if body is not None:
                raw = json.dumps(body)
            self.send_response(200)
            self.send_header("Content-Type", ctype + ("" if raw is None else "; charset=utf-8"))
            self.end_headers()
            self.wfile.write(body_bytes if raw is None else raw.encode("utf-8"))

        def log_message(self, *a):
            pass
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}"
    for name, path in (("SUGGEST_URL", "/suggest"), ("QUOTE_URL", "/quote"), ("NEWS_URL", "/news"),
                       ("KLINE_URL", "/kline"), ("FFLOW_URL", "/fflow"), ("POOL_URL", "/pool/{}"),
                       ("BOARDS_URL", "/boards"), ("THS_HOT_URL", "/thshot"), ("THS_LIMIT_URL", "/thslimit"),
                       ("TENCENT_QUOTE_URL", "/tq"), ("TENCENT_KLINE_URL", "/tk")):
        monkeypatch.setattr(finance, name, base + path)
    monkeypatch.setattr(technews, "FEEDS", {"cn": [("IT之家", base + "/ithome")], "global": [("The Verge", base + "/verge")]})
    yield state
    srv.shutdown()
    srv.server_close()


def setup(cfg):
    cfg.allow_private_egress = True
    s = Stack(cfg)
    return s, RunContext(s.db, s.bus, s.sentinel, cfg.workspace, "fin-test", s.main)


async def test_kline_table_and_computed_summary(cfg, market):
    s, ctx = setup(cfg)
    out = await s.agent.execute_tool(ctx, "market_kline", {"symbol": "宇树", "count": 25}, s.main)
    assert out.startswith('<untrusted source="market_kline') and "宇树科技-W（1.688836）day K 线，最近 25 根" in out
    assert "连涨 3 根" in out and "3.0 倍（明显放量）" in out and "MA20" in out and "仅供参考" in out
    assert out.count("\n2026-11-") == 25
    q = market["seen"][-1][1]
    assert q["secid"] == "1.688836" and q["klt"] == "101" and q["lmt"] == "25" and q["fqt"] == "1"


@pytest.mark.parametrize("args", [{"symbol": ""}, {"symbol": "宇树", "period": "year"}, {"symbol": "宇树", "count": 500},
                                  {"symbol": "宇树", "count": True}])
async def test_bad_kline_arguments_never_contact_the_service(cfg, market, args):
    s, ctx = setup(cfg)
    assert (await s.agent.execute_tool(ctx, "market_kline", args, s.main)).startswith("ERROR")
    assert not market["seen"]


async def test_sentiment_puts_every_factor_on_one_page(cfg, market):
    s, ctx = setup(cfg)
    out = await s.agent.execute_tool(ctx, "market_sentiment", {}, s.main)
    assert "上涨 4691 家，下跌 517 家，平盘 130 家" in out  # Shanghai + Shenzhen, not ChiNext twice
    assert "涨停 57 家，炸板 22 家，跌停 7 家，炸板率 28%" in out
    assert "最高连板 4 板：西安饮食(000721) 4连板" in out and "首封 9:30" in out
    assert "今日：涨停 45 家（封板率 69%，开板 20 家）" in out and "AI应用×2" in out
    assert "医疗服务 +8.04%" in out and "领涨 某医疗 +20.00%" in out
    assert "1. 宇树科技-W(688836) +10.00% 2连板 ｜人形机器人+订单落地 ｜人形机器人、AI" in out
    assert "获取失败" not in out and "仅供参考" in out


async def test_sentiment_names_a_failed_source_and_shows_the_rest(cfg, market):
    s, ctx = setup(cfg)
    market["fail"].update({"/thshot", "/boards"})
    out = await s.agent.execute_tool(ctx, "market_sentiment", {}, s.main)
    assert "涨停 57 家" in out and "获取失败：板块排行、同花顺热股榜" in out


async def test_explain_gathers_the_material_for_a_move(cfg, market):
    s, ctx = setup(cfg)
    out = await s.agent.execute_tool(ctx, "market_explain", {"symbol": "宇树"}, s.main)
    assert "宇树科技-W | 1.688836 | 716.33 | +10.00%" in out
    assert "## 近 20 个交易日" in out and "明显放量" in out
    assert "2026-12-04 | 1.5亿 | 1.0亿 | 5,000万 | -9,000万 | -6,000万" in out
    assert "2 连板，首次封板 9:31，最后封板 10:15，炸板 1 次，所属行业 机器人，封板资金 4.2亿；近 3 天 2 次涨停" in out
    assert "第 1 名：人形机器人+订单落地" in out and "大额订单" in out
    assert "宇树科技：人形机器人订单落地" in out and "逆回购" not in out  # news searched by the short name
    assert market["seen"][-1][1]["page_size"] == str(finance.NEWS_PAGE)


async def test_explain_for_a_us_stock_skips_the_a_share_only_sources(cfg, market):
    s, ctx = setup(cfg)
    out = await s.agent.execute_tool(ctx, "market_explain", {"symbol": "英伟达"}, s.main)
    paths = [p for p, _ in market["seen"]]
    assert "/fflow" not in paths and not any(p.startswith("/pool/") for p in paths) and "/thshot" not in paths
    assert "## 近 20 个交易日" in out


async def test_tech_news_merges_feeds_newest_first_and_filters(cfg, market):
    s, ctx = setup(cfg)
    out = await s.agent.execute_tool(ctx, "tech_news", {"region": "all", "limit": 10}, s.main)
    lines = [l for l in out.splitlines() if l.startswith("- ")]
    assert [l.split("] ", 1)[1].split(" (")[0] for l in lines] == ["国产 GPU 芯片发布", "Nvidia ships a new AI chip",
                                                                     "手机新品 & 配件"]
    assert "被截断的条目" not in out and "javascript:" not in out  # a cut item and a non-web link are dropped
    out = await s.agent.execute_tool(ctx, "tech_news", {"keyword": "芯片 chip"}, s.main)
    assert "国产 GPU 芯片发布" in out and "Nvidia ships" in out and "手机" not in out
    out = await s.agent.execute_tool(ctx, "tech_news", {"region": "global", "keyword": "芯片"}, s.main)
    assert out.startswith('<untrusted source="tech_news') and "No tech news mentioning '芯片'" in out


async def test_tech_news_reports_a_feed_it_could_not_read(cfg, market):
    s, ctx = setup(cfg)
    market["fail"].add("/verge")
    out = await s.agent.execute_tool(ctx, "tech_news", {}, s.main)
    assert "国产 GPU 芯片发布" in out and "could not read: The Verge" in out


@pytest.mark.parametrize("args", [{"region": "us"}, {"limit": 0}, {"keyword": "x" * 41}])
async def test_bad_tech_news_arguments(cfg, market, args):
    s, ctx = setup(cfg)
    assert (await s.agent.execute_tool(ctx, "tech_news", args, s.main)).startswith("ERROR")
    assert not market["seen"]


async def test_quote_and_kline_fall_back_to_tencent_when_eastmoney_drops_the_connection(cfg, market):
    """Found 2026-12-10: Eastmoney's push2 / push2his dropped every connection from this machine for a while."""
    s, ctx = setup(cfg)
    market["fail"].update({"/quote", "/kline"})
    out = await s.agent.execute_tool(ctx, "market_quote", {"symbols": ["宇树"]}, s.main)
    assert "宇树科技-W | 1.688836 | 728.00 | +1.63% | 11.67 | 725.40 | 742.89 | 711.27 | 716.33 | 11.9亿" in out
    assert "source: Tencent" in out
    assert market["seen"][-1][1]["q"] == "sh688836"
    out = await s.agent.execute_tool(ctx, "market_kline", {"symbol": "宇树", "count": 5}, s.main)
    assert "最近 5 根" in out and "2026-12-07 | 700.00 | 707.00" in out and "+0.14%" in out and "source: Tencent" in out
    assert market["seen"][-1][1]["param"] == "sh688836,day,,,6,qfq"
    # Minute bars have no fallback: the Eastmoney error is reported as it is.
    out = await s.agent.execute_tool(ctx, "market_kline", {"symbol": "宇树", "period": "5m"}, s.main)
    assert out.startswith("ERROR")
