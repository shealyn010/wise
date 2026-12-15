"""MCP results as text for the model: files keep their reference (name, uri, type, size), base64 never gets through.

The bug class (as in Onyx PR #19664): a file in a tool result reaches the model as base64 — thousands of tokens of
noise per attachment — while what the file *is* gets lost. Results are built with the installed SDK's types.
"""
import base64
import json
import re
import sys
from pathlib import Path

import pytest
from mcp_types import (AudioContent, BlobResourceContents, CallToolResult, EmbeddedResource, ImageContent,
                       ResourceLink, TextContent, TextResourceContents)

from wisp.clip import clip_json
from wisp.mcp_hub import MAX_RESULT, render_result, strip_base64
from wisp.middleware.context_window import estimate

DEMO = str(Path(__file__).with_name("mcp_demo_server.py"))
B64_LEFT = re.compile(r"[A-Za-z0-9+/]{40,}")  # what's left of base64 if any got through


def attachment(i: int, n: int = 4096) -> str:
    return base64.b64encode(bytes((i * 31 + k * 7) % 256 for k in range(n))).decode()


def text(t: str) -> TextContent:
    return TextContent(type="text", text=t)


def old_render(result: CallToolResult) -> str:
    """The rendering before this change, kept here only to measure against."""
    parts = []
    for block in result.content or []:
        kind = getattr(block, "type", "")
        parts.append(block.text if kind == "text" else f"[{kind or 'content'} omitted]")
    if result.structured_content and not parts:
        parts.append(json.dumps(result.structured_content, ensure_ascii=False))
    return clip_json("\n".join(parts) or "(empty result)", MAX_RESULT, "Ask the tool for the next page or fewer fields.")


def new_render(result: CallToolResult) -> str:
    return clip_json(render_result(result), MAX_RESULT, "Ask the tool for the next page or fewer fields.")


def files_result(as_text: bool) -> CallToolResult:
    files = {"files": [{"name": f"log{i}.txt", "mime_type": "text/plain", "size": 4096, "data": attachment(i)}
                       for i in (1, 2)]}
    if as_text:  # what most servers send: the JSON as a text block (and the same again as structured content)
        return CallToolResult(content=[text(json.dumps(files))], structured_content=files)
    return CallToolResult(content=[], structured_content=files)


@pytest.mark.parametrize("as_text", [True, False])
def test_two_4kib_attachments_before_and_after(as_text, capsys):
    result = files_result(as_text)
    before, after = old_render(result), new_render(result)
    with capsys.disabled():
        print(f"\n  two 4 KiB attachments ({'text block' if as_text else 'structured only'}): "
              f"{estimate(before)} -> {estimate(after)} tokens ({len(before)} -> {len(after)} chars)")
    assert attachment(1)[:40] in before  # the measurement is of the real leak
    assert not B64_LEFT.search(after)
    assert estimate(after) < 150 < 2500 < estimate(before)
    data = json.loads(after)  # still JSON, every file still named
    assert [(f["name"], f["mime_type"], f["size"]) for f in data["files"]] == [("log1.txt", "text/plain", 4096),
                                                                              ("log2.txt", "text/plain", 4096)]
    assert data["files"][0]["data"] == "[base64, ~4 KB omitted]"


def test_binary_blocks_keep_their_reference_never_their_bytes():
    result = CallToolResult(content=[
        ImageContent(type="image", data=attachment(3), mime_type="image/png"),
        AudioContent(type="audio", data=attachment(4, 1000), mime_type="audio/wav"),
        ResourceLink(type="resource_link", name="report.pdf", uri="tickets://7/report.pdf",
                     mime_type="application/pdf", size=12288, description="Monthly report"),
        EmbeddedResource(type="resource", resource=BlobResourceContents(
            uri="tickets://7/dump.bin", mime_type="application/octet-stream", blob=attachment(5))),
        EmbeddedResource(type="resource", resource=TextResourceContents(
            uri="tickets://7/notes.md", mime_type="text/markdown", text="# Notes\nRestart fixed it.")),
    ])
    out = new_render(result).splitlines()
    assert out == ["[image image/png, ~4 KB omitted]",
                   "[audio audio/wav, ~1000 B omitted]",
                   "[file report.pdf (application/pdf, 12 KB) uri=tickets://7/report.pdf] Monthly report",
                   "[resource uri=tickets://7/dump.bin (application/octet-stream, ~4 KB), binary content omitted]",
                   "[resource uri=tickets://7/notes.md (text/markdown)]", "# Notes", "Restart fixed it."]


def test_embedded_text_is_cleaned_and_clipped():
    long = "line\n" * 4000
    blob = json.dumps({"name": "a.png", "data": attachment(1)})
    result = CallToolResult(content=[
        EmbeddedResource(type="resource", resource=TextResourceContents(uri="r://long", text=long)),
        EmbeddedResource(type="resource", resource=TextResourceContents(uri="r://json", text=blob))])
    out = render_result(result)
    assert "Read the resource for the rest." in out and len(out) < 9_000
    assert '"data": "[base64, ~4 KB omitted]"' in out and not B64_LEFT.search(out)


def test_base64_in_plain_text_goes_and_the_rest_stays():
    png = attachment(6, 3000)
    mime = "\n".join(attachment(7, 2000)[i:i + 76] for i in range(0, len(attachment(7, 2000)), 76))
    keep = ["src/wisp/middleware/context_window/estimate/" * 6,  # a long path: many slashes
            "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855" * 4,  # hex
            "https://example.com/a/b?c=d&e=f", "550e8400-e29b-41d4-a716-446655440000",
            "snake_case_identifier_" * 10, "Ticket 2: Export CSV is empty"]
    t = "\n".join([f"logo: data:image/png;base64,{png} (inline)", f"mail body:\n{mime}\nRegards", *keep])
    out = strip_base64(t)
    assert "logo: data:image/png;base64,[base64, ~3 KB omitted] (inline)" in out
    assert "mail body:\n[base64, ~2 KB omitted]\nRegards" in out
    assert all(k in out for k in keep)
    assert not B64_LEFT.search(out.replace(keep[0], "").replace(keep[1], "").replace(keep[4], ""))


def test_json_text_still_parses_and_is_untouched_without_base64():
    pretty = json.dumps({"files": [{"name": "a", "data": "short"}, {"name": "b", "data": "deadbeef" * 16}]}, indent=2)
    assert render_result(CallToolResult(content=[text(pretty)])) == pretty  # nothing to drop: formatting kept
    nested = {"items": [{"attachment": {"blob": attachment(8)}, "note": f"see {attachment(9, 600)}"}]}
    out = json.loads(render_result(CallToolResult(content=[text(json.dumps(nested))])))
    assert out == {"items": [{"attachment": {"blob": "[base64, ~4 KB omitted]"}, "note": "see [base64, ~600 B omitted]"}]}


async def test_attachments_over_real_stdio(stack):
    hub = stack.db.mcp
    hub.add("demo", sys.executable, [DEMO], {"DEMO_TOKEN": "x"}, description="Ticket tracker")
    try:
        out, err = await hub.call("demo", "ticket_files", {"id": 7})
    finally:
        await hub.close_all()
    assert not err and not B64_LEFT.search(out)
    lines = out.splitlines()
    files = json.loads(lines[0])["files"]
    assert [f["name"] for f in files] == ["log1.txt", "log2.txt"] and files[0]["data"] == "[base64, ~4 KB omitted]"
    assert lines[1:] == ["[image image/png, ~4 KB omitted]",
                         "[resource uri=tickets://7/dump.bin (application/octet-stream, ~4 KB), binary content omitted]",
                         "[file report.pdf (application/pdf, 12 KB) uri=tickets://7/report.pdf]"]
    assert estimate(out) < 200
