"""Nightly consolidation of long-term memory: the light pass of openJiuwen's "AutoDreaming".

- Duplicates: a memory added since the last pass that says the same as an earlier one (each covers >= 90% of the
  other) replaces it; the older one is superseded, with the reason recorded.
- Consolidation never launders trust: only memories of the same trust class are merged (the user's own words /
  inferences / outside content). Something from outside content is never folded into what the user said.
- Decay: memories that are not part of the profile and have not been shown for DECAY_DAYS are archived: out of
  the prompt, still found by memory_search.
- Incremental and resumable: a cursor (the last memory id handled) is saved after every batch, so a pass that is
  cut short continues where it stopped, and each pass only looks at what is new. At most BATCH per pass.

The deep pass (a model judging conflicts such as "lives in Hangzhou" vs "moved to Shanghai") is not here yet:
during a conversation the model names what a new fact replaces (memory_write replaces=[id]); a nightly model
pass costs tokens every day and is a decision for later (docs/memory-project-log.md).
"""
from __future__ import annotations

from .text import coverage

DUPLICATE = 0.9
DECAY_DAYS = 180
BATCH = 500
TRUST_CLASS = {"user_said": "user", "user_confirmed": "user", "legacy": "user", "inferred": "inferred",
               "outside": "outside"}


def due(store, now: float) -> bool:
    last = float(store.meta("consolidated_at") or 0)
    return now - last >= 86400


def run(store, now: float | None = None) -> dict:
    now = store.db.clock.now() if now is None else now
    cursor = int(store.meta("consolidate_cursor") or 0)
    fresh = store.added_since(cursor, BATCH)
    merged = 0
    for new in fresh:
        current = store.get(new["id"])
        if not current or current["status"] != "active":
            cursor = new["id"]
            continue
        cls = TRUST_CLASS.get(new["trust"], new["trust"])
        for old in store.active():
            if old["id"] >= new["id"] or TRUST_CLASS.get(old["trust"], old["trust"]) != cls:
                continue
            if coverage(old["content"], new["content"]) >= DUPLICATE and \
                    coverage(new["content"], old["content"]) >= DUPLICATE:
                merged += store.merge(old["id"], new["id"], "duplicate")
        cursor = new["id"]
        store.meta("consolidate_cursor", str(cursor))  # checkpoint: a pass cut short resumes here
    archived = store.archive_unused(now - DECAY_DAYS * 86400)
    store.meta("consolidated_at", str(now))
    store.export()
    report = {"checked": len(fresh), "merged": merged, "archived": len(archived), "cursor": cursor}
    store.event("consolidated", None, **report)
    return report
