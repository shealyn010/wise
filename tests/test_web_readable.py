"""web_fetch reads Chinese finance sites as they are: GBK pages declared only in <meta>, HTML sent without an HTML
content type, JSON whose Chinese is \\u-escaped (six characters each, so it hit the length limit six times sooner),
JSONP, and thin Next.js pages whose content is in script data. Found in a real run (2026-12-07) where the Runs page
showed "result cut" on Sina (mojibake) and CLS (raw HTML)."""
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from wisp import connectors as C
from wisp.clip import MARK

FEED = {"result": {"status": {"code": 0}, "data": {"feed": {"list": [
    {"id": i, "rich_text": f"第{i}条快讯：半导体板块走强", "tag": [{"name": "公司"}]} for i in range(400)]}}}}
PAGES = {
    "/gbk": ("text/html", "<html><head><meta charset=gb2312><title>上证指数</title></head>"
                          "<body><p>大盘走势</p></body></html>".encode("gbk")),
    "/gbk-header": ("text/html; charset=GBK", "<html><body><p>宇树科技</p></body></html>".encode("gbk")),
    "/untyped-html": ("application/octet-stream", b"<!DOCTYPE html><html><head><title>T</title></head>"
                                                  b"<body><script>var junk=1</script><p>visible</p></body></html>"),
    "/feed": ("application/json", json.dumps(FEED).encode()),  # ensure_ascii: every Chinese character as \uXXXX
    "/jsonp": ("application/javascript", ("cb(" + json.dumps({"name": "半导体"}) + ");").encode()),
    "/next": ("text/html", ('<html><body><p>loading</p><script id="__NEXT_DATA__" type="application/json">'
                            + json.dumps({"props": {"items": ["电报一", "电报二"]}}) + "</script></body></html>").encode()),
    "/text": ("text/plain", "plain {not json".encode()),
}


@pytest.fixture(scope="module")
def site():
    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            ctype, body = PAGES[self.path]
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass
    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


async def test_gbk_declared_in_meta_is_decoded(site):
    out = await C.web_fetch(site + "/gbk")
    assert "# 上证指数" in out and "大盘走势" in out


async def test_gbk_declared_in_header_is_decoded(site):
    assert "宇树科技" in await C.web_fetch(site + "/gbk-header")


def test_undeclared_non_utf8_falls_back_to_gb18030():
    assert C.decode_body("沪深300".encode("gbk"), None) == "沪深300"
    assert C.decode_body("沪深300".encode("utf-8"), None) == "沪深300"
    assert C.decode_body(b"abc", "no-such-charset") == "abc"


async def test_html_without_an_html_content_type_is_still_read_as_text(site):
    out = await C.web_fetch(site + "/untyped-html")
    assert "visible" in out and "<!DOCTYPE" not in out and "junk" not in out


async def test_escaped_json_is_decoded_and_cut_between_items(site):
    out = await C.web_fetch(site + "/feed")
    assert "\\u" not in out and "第0条快讯：半导体板块走强" in out
    body, note = out.rsplit("\n", 1)
    assert note.startswith(MARK)
    assert body.endswith("]},")                                        # ends on a whole item (after its tag list)
    nxt = int(note.rsplit("start=", 1)[1].split(" ")[0])
    later = await C.web_fetch(site + "/feed", start=nxt)
    assert later.split("\n", 1)[1].lstrip().startswith('{"id":')      # and reading on starts at the next one


async def test_jsonp_is_unwrapped(site):
    out = await C.web_fetch(site + "/jsonp")
    assert "(JSONP, callback removed)" in out and '"name":"半导体"' in out


async def test_thin_next_page_gets_its_script_data(site):
    out = await C.web_fetch(site + "/next")
    assert "## Page data (__NEXT_DATA__)" in out and "电报二" in out


async def test_plain_text_that_is_not_json_is_left_alone(site):
    assert (await C.web_fetch(site + "/text")).endswith("plain {not json")


def test_json_lines_round_trips():
    data = {"a": [1, {"b": ["x", []]}, None], "c": {}, "中": "文"}
    assert json.loads(C.json_lines(data)) == data
