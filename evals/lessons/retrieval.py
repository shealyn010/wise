"""Does a request find the lesson that would help it? Offline: no model is called, nothing here says that a found
lesson makes an answer better (evals/lessons/real.py measures that).

    python -m evals.lessons.retrieval [--set dev|heldout|both] [--out FILE] [--misses]

Two labelled sets, both JSON files next to this one:
- dev: the 28 lessons DeepSeek wrote in the calibration of 2026-12-25 with that day's real requests, plus a few
  hand-written topics. The matching was developed on it, so its numbers flatter the method.
- heldout: 16 lessons and 75 requests on other topics, written and labelled by a separate agent that had not seen the
  matching code. Never tune on it: once a parameter is chosen by looking at its misses, it is a second dev set.

Each request is asked twice: with every lesson active (up to TOP_K may be shown: the metrics below) and with every
lesson still on trial (`trial_*`: at most one is shown, which is where every new lesson starts).
- recall: found relevant lessons / min(TOP_K, relevant lessons); hit_rate: requests that found at least one
- precision: relevant / shown, not counting lessons labelled `ok` (on topic, harmless, not needed)
- false_trigger: requests that need no lesson but got one that isn't even `ok`
- lessons, tokens: shown per request, and the estimated size of the note put in front of the model
"""
from __future__ import annotations

import argparse
import hashlib
import json
import tempfile
import time
from collections import defaultdict
from pathlib import Path

from wisp import experience as X
from wisp.db import DB
from wisp.memory import recall

HERE = Path(__file__).parent
SETS = {"dev": HERE / "retrieval_dev.json", "heldout": HERE / "retrieval_heldout.json"}


def load(name: str) -> dict:
    data = json.loads(SETS[name].read_text(encoding="utf-8"))
    ids = [x["id"] for x in data["lessons"]]
    assert len(set(ids)) == len(ids), "duplicate lesson id"
    assert {r for q in data["queries"] for r in q["relevant"] + q["ok"]} <= set(ids), "unknown lesson id"
    return data


def digest(name: str) -> str:
    """Of the parsed data, so line endings and indentation don't matter."""
    return hashlib.sha256(json.dumps(load(name), ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:16]


def fill(db, lessons: list[dict], status: str) -> dict[int, str]:
    out = {}
    now = db.clock.now()
    for x in lessons:  # inserted directly: add() would drop the near-duplicates this is meant to include
        row = dict(created=now, updated=now, text=x["text"], trigger=x["trigger"], asked=x["asked"], status=status,
                   source="eval", outcome="eval")
        columns = {c["name"] for c in db.all("PRAGMA table_info(experiences)")}
        out[db.insert("experiences", **{k: v for k, v in row.items() if k in columns})] = x["id"]
    return out


def mean(xs) -> float:
    xs = list(xs)
    return round(sum(xs) / len(xs), 4) if xs else 0.0


def ask(name: str, status: str) -> list[dict]:
    data = load(name)
    rows = []
    with tempfile.TemporaryDirectory() as tmp:
        db = DB(Path(tmp) / "r.db")
        try:
            names = fill(db, data["lessons"], status)
            for q in data["queries"]:
                t = time.perf_counter()
                got = X.retrieve(db, q["ask"])
                ms = (time.perf_counter() - t) * 1000
                rows.append({**q, "got": [names[r["id"]] for r in got], "ms": ms, "tokens": recall.tokens(X.block(got))})
        finally:
            db._conn.close()
    return rows


def measure(rows: list[dict]) -> dict:
    need = [r for r in rows if r["relevant"]]
    none = [r for r in rows if not r["relevant"]]
    judged = [g in r["relevant"] for r in rows for g in r["got"] if g not in r["ok"]]
    hit = [bool(set(r["got"]) & set(r["relevant"])) for r in need]
    wrong = [bool(set(r["got"]) - set(r["ok"])) for r in none]
    ms = sorted(r["ms"] for r in rows)
    kinds = defaultdict(lambda: [0, 0])
    for r, bad in list(zip(need, (not h for h in hit))) + list(zip(none, wrong)):
        kinds[r["kind"]][0] += not bad
        kinds[r["kind"]][1] += 1
    return {
        "recall": mean(len(set(r["got"]) & set(r["relevant"])) / min(X.TOP_K, len(r["relevant"])) for r in need),
        "precision": mean(judged), "hit_rate": mean(hit), "false_trigger": mean(wrong),
        "lessons": mean(len(r["got"]) for r in rows), "tokens": mean(r["tokens"] for r in rows),
        "ms_p50": round(ms[len(ms) // 2], 2), "ms_p95": round(ms[int(len(ms) * .95)], 2),
        "counts": {"need": len(need), "hit": sum(hit), "need_none": len(none), "false": sum(wrong),
                   "shown": len(judged), "shown_right": sum(judged)},
        "right_by_kind": {k: f"{a}/{b}" for k, (a, b) in kinds.items()}}


def run(name: str) -> dict:
    trial = measure(ask(name, "candidate"))
    return {"hash": digest(name), **measure(ask(name, "active")),
            **{f"trial_{k}": trial[k] for k in ("precision", "hit_rate", "false_trigger", "lessons", "tokens")}}


def main(argv=None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--set", choices=[*SETS, "both"], default="both")
    p.add_argument("--out")
    p.add_argument("--misses", action="store_true", help="print what went wrong (dev set only)")
    a = p.parse_args(argv)
    names = list(SETS) if a.set == "both" else [a.set]
    result = {n: run(n) for n in names}
    print(json.dumps(result, ensure_ascii=False, indent=1))
    if a.misses and "dev" in names:
        for r in ask("dev", "active"):
            got, rel = set(r["got"]), set(r["relevant"])
            if (rel and not got & rel) or got - rel - set(r["ok"]):
                print(r["kind"], "|", r["ask"], "->", r["got"], "wanted", r["relevant"])
    if a.out:
        Path(a.out).write_text(json.dumps(result, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
