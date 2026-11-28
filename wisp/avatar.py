"""The agent's avatar: candidates are created first and only take effect once activated.

There is no image model in this stack, so the agent draws avatars as SVG. Any SVG it writes is rebuilt from
an allowlist (no scripts, no links, no external references, no CSS) and only ever shown through <img>/<image>,
where SVG can't run code anyway. Users can also upload a small PNG/JPEG/WebP/GIF.
"""
from __future__ import annotations

import base64
import hashlib
import re
import xml.etree.ElementTree as ET

SVG_NS = "http://www.w3.org/2000/svg"
MAX_SVG = 20_000
MAX_ELEMENTS = 300
MAX_UPLOAD = 512 * 1024

ELEMENTS = {"svg", "g", "path", "circle", "ellipse", "rect", "line", "polyline", "polygon", "defs",
            "linearGradient", "radialGradient", "stop"}
SHAPES = {"path", "circle", "ellipse", "rect", "line", "polyline", "polygon"}
ATTRS = {"d", "cx", "cy", "r", "rx", "ry", "x", "y", "x1", "y1", "x2", "y2", "fx", "fy", "width", "height",
         "points", "fill", "stroke", "stroke-width", "stroke-linecap", "stroke-linejoin", "stroke-dasharray",
         "opacity", "fill-opacity", "stroke-opacity", "fill-rule", "transform", "viewBox", "id", "offset",
         "stop-color", "stop-opacity", "gradientUnits", "gradientTransform", "preserveAspectRatio"}
URL_REF = re.compile(r"^url\(#[A-Za-z][\w-]{0,40}\)$")
SAFE_VALUE = re.compile(r"^[#\w\s.,%()+\-]*$")
ID = re.compile(r"^[A-Za-z][\w-]{0,40}$")
MAGIC = {b"\x89PNG\r\n\x1a\n": "image/png", b"\xff\xd8\xff": "image/jpeg", b"GIF87a": "image/gif",
         b"GIF89a": "image/gif"}


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _clean_value(name: str, value: str) -> str | None:
    value = value.strip()
    if len(value) > 4000 or not SAFE_VALUE.match(value):
        return None
    if "url(" in value.lower():
        return value if name in ("fill", "stroke") and URL_REF.match(value) else None
    if name == "id" and not ID.match(value):
        return None
    return value


def sanitize_svg(source: str) -> str:
    """Rebuild an SVG from allowed elements and attributes only. Raises ValueError if nothing usable."""
    if not isinstance(source, str) or not source.strip():
        raise ValueError("empty SVG")
    if len(source) > MAX_SVG:
        raise ValueError(f"SVG is too large (max {MAX_SVG} characters)")
    if re.search(r"<!(DOCTYPE|ENTITY)", source, re.I):
        raise ValueError("DOCTYPE/ENTITY declarations aren't allowed")
    try:
        root = ET.fromstring(source.strip())
    except ET.ParseError as e:
        raise ValueError(f"not valid SVG/XML ({e})") from None
    if _local(root.tag) != "svg":
        raise ValueError("the root element must be <svg>")
    count = 0

    def copy(src, parent):
        nonlocal count
        name = _local(src.tag)
        if name not in ELEMENTS:
            return  # dropped with its children (script, foreignObject, image, use, a, style, text, ...)
        count += 1
        if count > MAX_ELEMENTS:
            raise ValueError(f"too many elements (max {MAX_ELEMENTS})")
        attrs = {}
        for key, value in src.attrib.items():
            key = _local(key)
            if key in ATTRS:
                clean = _clean_value(key, value)
                if clean is not None:
                    attrs[key] = clean
        el = ET.Element(name, attrs) if parent is None else ET.SubElement(parent, name, attrs)
        for child in src:
            copy(child, el)
        return el

    out = copy(root, None)
    if not any(_local(el.tag) in SHAPES for el in out.iter()):
        raise ValueError("the SVG has no drawable shapes")
    out.set("xmlns", SVG_NS)
    if "viewBox" not in out.attrib:
        out.set("viewBox", "0 0 100 100")
    out.attrib.pop("width", None)
    out.attrib.pop("height", None)
    return ET.tostring(out, encoding="unicode")


def sniff_image(data: bytes) -> str:
    """MIME type of an uploaded avatar from its magic bytes (never from the client's claim)."""
    if len(data) > MAX_UPLOAD:
        raise ValueError(f"image is too large (max {MAX_UPLOAD // 1024} KB)")
    for magic, mime in MAGIC.items():
        if data.startswith(magic):
            return mime
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    raise ValueError("upload a PNG, JPEG, WebP or GIF image")


def demo_svg(description: str, base: str = "") -> str:
    """A deterministic little creature for DemoBrain: colour and shape follow the description."""
    h = hashlib.sha256((base + description).encode()).digest()
    hue = h[0] * 360 // 256
    color = re.search(r"#[0-9a-fA-F]{6}\b", description)
    fill = color.group(0) if color else f"hsl({hue},70%,62%)"
    bump = 30 + h[1] % 20
    return (f'<svg xmlns="{SVG_NS}" viewBox="0 0 100 100">'
            f'<circle cx="50" cy="50" r="48" fill="#fff8ef"/>'
            f'<path d="M22 62C14 36 36 30 50 {bump - 18}C49 30 78 30 82 52C90 80 66 88 50 82C34 92 24 80 22 62Z" '
            f'fill="{fill}"/>'
            f'<ellipse cx="40" cy="58" rx="4" ry="6" fill="#ffffff"/><ellipse cx="62" cy="58" rx="4" ry="6" fill="#ffffff"/>'
            f'<path d="M44 70Q51 75 58 70" stroke="#ffffff" stroke-width="3" fill="none" stroke-linecap="round"/></svg>')


# -- storage ------------------------------------------------------------------------
def create(db, kind: str, mime: str, content: str, prompt: str = "", parent_id: int | None = None,
           untrusted: bool = False, source: str = "agent") -> int:
    return db.insert("avatars", kind=kind, mime=mime, content=content, prompt=prompt[:300], parent_id=parent_id,
                     untrusted=int(untrusted), source=source, created=db.clock.now())


def body(row: dict) -> bytes:
    return row["content"].encode() if row["kind"] == "svg" else base64.b64decode(row["content"])


def activate(db, avatar_id: int | None) -> None:
    if avatar_id is not None and db.get("avatars", avatar_id) is None:
        raise KeyError(avatar_id)
    db.update("profile", 1, avatar_id=avatar_id)


def public(row: dict, active_id: int | None) -> dict:
    return {"id": row["id"], "kind": row["kind"], "prompt": row["prompt"], "parent_id": row["parent_id"],
            "source": row["source"], "created": row["created"], "active": row["id"] == active_id,
            "url": f"/api/avatars/{row['id']}/image"}
