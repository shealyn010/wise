"""Shortening text for the model, never silently.

A cut result that looks complete is worse than a long one: the model (or the next workflow step) believes it saw
everything. So every cut here says what was kept and what the whole was, says how to get the rest when there is a
way, cuts at a line end, and keeps JSON valid by dropping list items instead of slicing through the middle.
The agent logs every result carrying MARK (activity kind 'truncated'), so a cut is visible when debugging a run.
"""
from __future__ import annotations

import json

MARK = "…(truncated:"


def clip(text: str, limit: int, more: str = "", start: int = 0) -> str:
    """At most `limit` characters of `text` (plus a short note), ending at a line break when one is near.
    `start` is where `text` begins in the whole (for a part read with an offset), so the note counts from there;
    "{next}" in `more` becomes the offset where the rest begins."""
    if len(text) <= limit:
        return text
    cut = text.rfind("\n", 0, limit)
    if cut < limit * 0.8:  # no line break near the end: cut mid-line rather than lose a fifth
        cut = limit
    note = f"{MARK} showing characters {start + 1}–{start + cut} of {start + len(text)}."
    more = more.replace("{next}", str(start + cut))
    return text[:cut].rstrip() + "\n" + note + (f" {more}" if more else "") + ")"


def clip_json(text: str, limit: int, more: str = "") -> str:
    """Like clip, but a JSON list (top level, or the longest list in a top-level object) loses whole items so what
    is left still parses. Anything else falls back to clip."""
    try:
        data = json.loads(text)
    except ValueError:
        return clip(text, limit, more)
    key, items = None, data
    if isinstance(data, dict):
        lists = [(k, v) for k, v in data.items() if isinstance(v, list)]
        if not lists:
            return clip(text, limit, more)
        key, items = max(lists, key=lambda kv: len(json.dumps(kv[1], ensure_ascii=False)))
    if not isinstance(items, list) or len(text) <= limit:
        return clip(text, limit, more)

    def render(k: int) -> str:
        part = items[:k]
        return json.dumps(part if key is None else {**data, key: part}, ensure_ascii=False)

    lo, hi = 0, len(items)  # the most items that fit, leaving room for the note
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if len(render(mid)) <= limit - 200:
            lo = mid
        else:
            hi = mid - 1
    if lo == 0:  # not even one item fits: plain cut
        return clip(text, limit, more)
    where = f" of the list {key!r}" if key is not None else ""
    note = f"{MARK} showing {lo} of {len(items)} items{where}; the JSON above is complete for those items."
    return render(lo) + "\n" + note + (f" {more}" if more else "") + ")"
