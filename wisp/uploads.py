"""Files the user attaches in chat (a resume, a photo, a document).

They are saved in the workspace under files/uploads/. Text is pulled out of documents right away (PDF, .docx, text)
into a .txt next to the file, so file_read works on it; an image is looked at later with image_read (the vision
model). The message gets one line per file telling the agent where it is. The user attached these themselves, so
they count as the user's own content, like pasted text.
"""
from __future__ import annotations

import re
import time
from pathlib import Path

from . import longdoc

MAX_BYTES = 15 * 1024 * 1024
IMAGE_MAGIC = {b"\x89PNG": "png", b"\xff\xd8\xff": "jpeg", b"GIF8": "gif", b"RIFF": "webp"}
DOC_SUFFIXES = {".pdf", ".docx"}
MAX_SCAN_PAGES = 10


def image_kind(raw: bytes) -> str | None:
    for magic, kind in IMAGE_MAGIC.items():
        if raw.startswith(magic) and (kind != "webp" or raw[8:12] == b"WEBP"):
            return kind
    return None


def clean_name(name: str) -> str:
    name = Path(str(name or "file").replace("\\", "/")).name
    name = re.sub(r"[^\w.\-]+", "_", name).strip("_.") or "file"  # \w keeps Chinese; no spaces: one token in the note
    stem, suffix = Path(name).stem[:60].strip("_") or "file", Path(name).suffix[:10].lower()
    return stem + suffix


def _other_image(raw: bytes) -> bytes | None:
    """PNG bytes of an image in another format Pillow reads (BMP, TIFF, ICO...), else None."""
    try:
        from PIL import Image
        import io
        img = Image.open(io.BytesIO(raw))
        img.load()
        out = io.BytesIO()
        img.convert("RGBA" if "A" in img.getbands() else "RGB").save(out, "PNG")
        return out.getvalue()
    except Exception:
        return None


def _scanned_pdf(path: Path, rel: str, raw: bytes) -> dict:
    """A PDF with no text (a scan, a photo saved as PDF): its pages' pictures are saved as PNGs to read with
    image_read mode=ocr."""
    import io
    from pypdf import PdfReader
    from PIL import Image
    pages = []
    for n, page in enumerate(PdfReader(io.BytesIO(raw)).pages[:MAX_SCAN_PAGES], 1):
        best = None
        for im in page.images:  # the biggest picture on the page is the scan
            try:
                pic = Image.open(io.BytesIO(im.data))
                pic.load()
            except Exception:
                continue
            if best is None or pic.size[0] * pic.size[1] > best.size[0] * best.size[1]:
                best = pic
        if best is not None:
            out = path.with_name(f"{path.stem}-p{n}.png")
            best.convert("RGB").save(out, "PNG")
            pages.append("uploads/" + out.name)
    if not pages:
        raise ValueError("no text and no page images in this PDF: attach photos or screenshots of the pages instead")
    path.write_bytes(raw)
    listed = ", ".join(pages)
    return {"path": rel, "kind": "scan", "text_path": "", "chars": 0, "pages": pages,
            "note": f"[Attached file: {rel} — a scanned PDF with no text; its pages are images {listed}: read them "
                    f"with image_read mode=ocr]"}


def save(files_dir: Path, name: str, raw: bytes) -> dict:
    """Store one attachment. Returns {path, kind, text_path, chars, note}; raises ValueError for what can't be used."""
    if not raw:
        raise ValueError("the file is empty")
    if len(raw) > MAX_BYTES:
        raise ValueError(f"the file is too large (max {MAX_BYTES // 1024 // 1024} MB)")
    name = clean_name(name)
    img = image_kind(raw)
    if not img and raw[:4] != b"%PDF" and (png := _other_image(raw)):  # BMP, TIFF...: kept as PNG
        raw, img, name = png, "png", Path(name).stem + ".png"
    suffix = Path(name).suffix
    if img and suffix not in (".png", ".jpg", ".jpeg", ".gif", ".webp"):
        name += "." + ("jpg" if img == "jpeg" else img)
    if not img and raw[:4] == b"%PDF" and suffix != ".pdf":
        name += ".pdf"
    folder = files_dir / "uploads"
    folder.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    path = folder / f"{stamp}-{name}"
    n = 1
    while path.exists():
        n += 1
        path = folder / f"{stamp}-{n}-{name}"
    rel = "uploads/" + path.name
    if img:
        path.write_bytes(raw)
        return {"path": rel, "kind": "image", "text_path": "", "chars": 0,
                "note": f"[Attached image: {rel} — look at it with image_read (mode=ocr to read its text)]"}
    try:
        text, _ = longdoc.extract(path.name, raw)
    except ValueError as e:
        if Path(path.name).suffix.lower() in DOC_SUFFIXES or raw[:4] == b"%PDF":
            if "scanned" in str(e) or "No text" in str(e):
                return _scanned_pdf(path, rel, raw)
            raise
        raise ValueError("only PDF, Word (.docx), text files and images can be attached") from None
    if Path(path.name).suffix.lower() in DOC_SUFFIXES:
        path.write_bytes(raw)
        text_path = path.with_name(path.name + ".txt")
    else:  # a text file is its own text: kept once, as UTF-8 (file_read reads UTF-8)
        text_path = path
    text_path.write_text(text, encoding="utf-8")
    trel = "uploads/" + text_path.name
    if text_path == path:
        return {"path": rel, "kind": "document", "text_path": rel, "chars": len(text),
                "note": f"[Attached file: {rel} ({len(text)} characters), read it with file_read]"}
    return {"path": rel, "kind": "document", "text_path": trel, "chars": len(text),
            "note": f"[Attached file: {rel} — its text is in {trel} ({len(text)} characters), read it with file_read]"}
