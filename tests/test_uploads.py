"""Files attached in chat: saved under files/uploads/, text pulled out of documents, images looked at with image_read."""
import base64
import io
import zipfile

import pytest
from fastapi.testclient import TestClient

from conftest import Stack
from wisp import uploads
from wisp.app import create_app
from wisp.tools import RunContext

PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 16


def text_pdf(text: str) -> bytes:
    stream = f"BT /F1 12 Tf 72 700 Td ({text}) Tj ET".encode()
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
            b"/Resources << /Font << /F1 5 0 R >> >> >>",
            b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out, offsets = io.BytesIO(), []
    out.write(b"%PDF-1.4\n")
    for i, o in enumerate(objs, 1):
        offsets.append(out.tell())
        out.write(b"%d 0 obj\n" % i + o + b"\nendobj\n")
    xref = out.tell()
    out.write(b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1))
    for off in offsets:
        out.write(b"%010d 00000 n \n" % off)
    out.write(b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref))
    return out.getvalue()


def docx(text: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("[Content_Types].xml", "<Types/>")
        z.writestr("word/document.xml", '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/'
                   f'2006/main"><w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body></w:document>')
    return buf.getvalue()


def test_documents_get_their_text_pulled_out(tmp_path):
    info = uploads.save(tmp_path, "我的简历.pdf", text_pdf("Python FastAPI Agent intern"))
    assert info["kind"] == "document" and info["path"].startswith("uploads/") and info["path"].endswith("我的简历.pdf")
    assert "Python FastAPI Agent intern" in (tmp_path / info["text_path"]).read_text(encoding="utf-8")
    assert "read it with file_read" in info["note"] and info["text_path"] in info["note"]
    w = uploads.save(tmp_path, "cv.docx", docx("熟悉 Python 与 MCP"))
    assert (tmp_path / w["text_path"]).read_text(encoding="utf-8").strip() == "熟悉 Python 与 MCP"
    t = uploads.save(tmp_path, "notes.txt", "求职意向：AI Agent 实习".encode("gb18030"))
    assert t["text_path"] == t["path"] and (tmp_path / t["path"]).read_text(encoding="utf-8") == "求职意向：AI Agent 实习"
    assert ".txt.txt" not in t["note"]


def test_images_names_and_refusals(tmp_path):
    img = uploads.save(tmp_path, "../../etc/简历截图", PNG)
    assert img["kind"] == "image" and img["path"].startswith("uploads/") and img["path"].endswith(".png")
    assert "/" not in img["path"][len("uploads/"):] and (tmp_path / img["path"]).read_bytes() == PNG
    assert "image_read" in img["note"]
    from pypdf import PdfWriter
    w, buf = PdfWriter(), io.BytesIO()
    w.add_blank_page(100, 100)
    w.write(buf)
    with pytest.raises(ValueError, match="no page images"):
        uploads.save(tmp_path, "scan.pdf", buf.getvalue())
    with pytest.raises(ValueError, match="only PDF"):
        uploads.save(tmp_path, "sheet.xlsx", b"PK\x03\x04junk")
    with pytest.raises(ValueError, match="empty"):
        uploads.save(tmp_path, "a.txt", b"")


def test_the_upload_endpoint(cfg):
    app = create_app(cfg)
    with TestClient(app, headers={"X-Wisp": "1"}) as c:
        r = c.post("/api/uploads", json={"name": "resume.pdf", "data": base64.b64encode(text_pdf("Hello CV")).decode()})
        assert r.status_code == 200 and r.json()["kind"] == "document"
        assert (cfg.workspace / "files" / r.json()["text_path"]).exists()
        assert c.post("/api/uploads", json={"name": "x.png", "data": "not base64!"}).status_code == 400
        bad = c.post("/api/uploads", json={"name": "x.exe", "data": base64.b64encode(b"MZ\x90\x00").decode()})
        assert bad.status_code == 400


async def test_image_read_uses_the_vision_model(cfg):
    s = Stack(cfg)
    ctx = RunContext(s.db, s.bus, s.sentinel, cfg.workspace, "img", s.main)
    info = uploads.save(cfg.workspace / "files", "cv.png", picture())
    out = await s.agent.execute_tool(ctx, "image_read", {"path": info["path"], "question": "简历上写了什么技能？"}, s.main)
    assert out.startswith(f"(files/{info['path']}, 300x200: what it shows") and s.db.one(
        "SELECT 1 FROM brain_usage WHERE reason='image_read'")
    out = await s.agent.execute_tool(ctx, "image_read", {"path": info["path"], "mode": "ocr", "region": "0,0,50,50"},
                                     s.main)
    assert out.startswith(f"(files/{info['path']}, 300x200, region 0,0,50,50: its text")
    assert "region is left,top" in await s.agent.execute_tool(ctx, "image_read", {"path": info["path"],
                                                                                  "region": "top half"}, s.main)
    (cfg.workspace / "files" / "notes.txt").write_text("hi", encoding="utf-8")
    assert "not an image" in await s.agent.execute_tool(ctx, "image_read", {"path": "notes.txt"}, s.main)
    assert "escapes" in await s.agent.execute_tool(ctx, "image_read", {"path": "../memory/user.md"}, s.main)


def picture(w=300, h=200, fmt="PNG", color="white") -> bytes:
    from PIL import Image, ImageDraw
    img = Image.new("RGB", (w, h), color)
    ImageDraw.Draw(img).rectangle((10, 10, 60, 60), fill="red")
    out = io.BytesIO()
    img.save(out, fmt)
    return out.getvalue()


def test_a_scanned_pdf_becomes_page_images(tmp_path):
    from PIL import Image
    pages = [Image.open(io.BytesIO(picture(400, 560))) for _ in range(2)]
    buf = io.BytesIO()
    pages[0].save(buf, "PDF", save_all=True, append_images=pages[1:])  # a "scan": pictures, no text
    info = uploads.save(tmp_path, "扫描简历.pdf", buf.getvalue())
    assert info["kind"] == "scan" and len(info["pages"]) == 2 and "image_read mode=ocr" in info["note"]
    for p in info["pages"]:
        assert (tmp_path / p).read_bytes().startswith(PNG[:4]) and p in info["note"]


def test_other_image_formats_are_kept_as_png(tmp_path):
    info = uploads.save(tmp_path, "photo.bmp", picture(fmt="BMP"))
    assert info["kind"] == "image" and info["path"].endswith("photo.png")
    assert (tmp_path / info["path"]).read_bytes().startswith(PNG[:4])
