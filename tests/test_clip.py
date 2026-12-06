"""No silent cuts: every shortened result says what was kept, how big the whole was and how to read on."""
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from conftest import ScriptedBrain, Stack, calls
from wisp import connectors as C
from wisp import tools as T
from wisp.brain import BrainReply
from wisp.clip import MARK, clip, clip_json
from wisp.tools import RunContext


def test_short_text_is_untouched():
    assert clip("abc", 10) == "abc" and clip_json('[1, 2]', 100) == '[1, 2]'


def test_clip_cuts_at_a_line_end_and_says_how_to_read_on():
    text = "\n".join(f"line {i:03d}" for i in range(100))          # 9 characters per line
    out = clip(text, 205, "Call again with start={next}.")
    body, note = out.rsplit("\n", 1)
    assert body.endswith("line 021") and "line 022" not in body       # whole lines only
    assert note == f"{MARK} showing characters 1–197 of {len(text)}. Call again with start=197.)"
    assert text[197:].lstrip("\n").startswith("line 022")              # the offset really continues the text


def test_clip_counts_from_the_offset_of_a_later_part():
    out = clip("x" * 500, 100, "start={next}", start=1000)
    assert "showing characters 1001–1100 of 1500" in out and "start=1100" in out


def test_clip_json_drops_whole_items_and_stays_valid():
    rows = [{"id": i, "title": f"ticket {i}", "body": "y" * 50} for i in range(200)]
    text = json.dumps({"total": 200, "items": rows})
    out = clip_json(text, 2000, "Ask for the next page.")
    body, note = out.rsplit("\n", 1)
    data = json.loads(body)                                            # still valid JSON
    assert data["total"] == 200 and data["items"] == rows[:len(data["items"])] and 0 < len(data["items"]) < 200
    assert note.startswith(f"{MARK} showing {len(data['items'])} of 200 items of the list 'items'")
    top = clip_json(json.dumps(rows), 1500)
    assert json.loads(top.rsplit("\n", 1)[0]) == rows[:len(json.loads(top.rsplit("\n", 1)[0]))]
    assert MARK in clip_json("not json " * 500, 300)                  # plain text falls back to clip


def test_workspace_file_read_marks_the_cut_and_reads_on(stack):
    ctx = RunContext(stack.db, stack.bus, stack.sentinel, stack.cfg.workspace, 'r', stack.main)
    text = "".join(f"row {i:05d}\n" for i in range(2000))               # 20 000 characters
    (ctx.files_dir).mkdir(parents=True, exist_ok=True)
    (ctx.files_dir / "big.txt").write_text(text, encoding="utf-8")
    import asyncio
    first = asyncio.run(T.h_file_read(ctx, {"path": "big.txt"}))
    assert MARK in first and f"of {len(text)}" in first
    nxt = int(first.rsplit("start=", 1)[1].split(" ")[0])
    second = asyncio.run(T.h_file_read(ctx, {"path": "big.txt", "start": nxt}))
    assert second.lstrip("\n").startswith(text[nxt:].lstrip("\n")[:20])
    assert "nothing from character" in asyncio.run(T.h_file_read(ctx, {"path": "big.txt", "start": 10 ** 6}))


@pytest.fixture
def long_page():
    body = ("<html><body>" + "".join(f"<p>paragraph {i:04d}</p>" for i in range(1500)) + "</body></html>").encode()

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass
    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}/"
    srv.shutdown()


async def test_web_fetch_says_the_total_and_reads_on_with_start(long_page):
    first = await C.web_fetch(long_page)
    assert MARK in first and "start=" in first and "paragraph 1499" not in first
    nxt = int(first.rsplit("start=", 1)[1].split(" ")[0])
    later = await C.web_fetch(long_page, start=nxt)
    assert later.startswith("HTTP 200") and f"showing characters {nxt + 1}–" in later
    last = await C.web_fetch(long_page, start=10 ** 6)
    assert "nothing from character" in last
    assert "start" in T.TOOLS["web_fetch"].parameters["properties"]


def test_mcp_tool_listing_keeps_every_argument_of_a_long_schema():
    props = {f"field_{i}": {"type": "string", "description": "d" * 100} for i in range(30)}
    raw = json.dumps({"type": "object", "properties": props, "required": ["field_0"]})
    out = T._schema_text(raw)
    assert all(f"field_{i}" in out for i in range(30)) and "field_0 (required): string" in out
    assert T._schema_text('{"type": "object"}') == '{"type": "object"}'  # short schemas stay as they are


async def test_a_cut_result_is_logged_for_the_run(cfg, tmp_path):
    ws = Stack(cfg, ScriptedBrain([calls(('file_read', {'path': 'big.txt'})), BrainReply('ok')]))
    files = ws.cfg.workspace / "files"
    files.mkdir(parents=True, exist_ok=True)
    (files / "big.txt").write_text("z" * 9000, encoding="utf-8")
    await ws.agent.send(ws.main, "read big.txt")
    await ws.idle()
    row = ws.db.one("SELECT * FROM activity WHERE kind='truncated'")
    assert row and "file_read" in row["summary"]
    span = ws.db.one("SELECT * FROM spans WHERE kind='tool' AND name='file_read'")
    assert span["detail"]["truncated"] is True
