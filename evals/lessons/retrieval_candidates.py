"""The other ways of finding a lesson that were considered, measured like the one in use (retrieval.py). Offline.

    python -m evals.lessons.retrieval_candidates [--out FILE]

The choice was made on the dev set. The held-out column was only added afterwards, to report it.
"""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

from evals.lessons import retrieval as R
from wisp import experience as X
from wisp.lesson_match import FIT
from wisp.memory import recall
from wisp.memory.text import grams

USED = X.similarity


def old(floor: float):
    def f(request, r):
        s = max(X.coverage(request, r["trigger"]), X.coverage(request, r["text"]))
        return s if s >= floor else 0.0
    return f


def both_ways(request, r):
    """Overlap coefficient: shared pairs over the shorter side, so length no longer matters."""
    q, best = X.tokens(request), 0.0
    for text in (r["trigger"], r["text"]):
        t = X.tokens(text)
        if q and t:
            best = max(best, len(q & t) / min(len(q), len(t)))
    return best if best >= X.MIN_COVERAGE else 0.0


def phrases(request, r):
    """The trigger split into its phrases; the best covered one counts."""
    q = set(grams(request.lower()))
    parts = [set(grams(p.lower(), singles=False)) for p in re.split(r"[\s,，、;；]+", r["trigger"])]
    best = max((len(p & q) / len(p) for p in parts if p), default=0.0)
    return best if best >= 0.5 else 0.0


def bm25(db, request, k=X.TOP_K):
    """Long-term memory's ranking: BM25 over trigger and over text, fused by rank."""
    rows = X.live(db)
    return recall.fuse([(1.0, recall.matches(recall.rank(rows, request, f))) for f in ("trigger", "text")])[:k]


CANDIDATES = {
    "before: trigger coverage, 0.3": old(0.3), "only a lower threshold, 0.15": old(0.15),
    "only a lower threshold, 0.07": old(0.07), "overlap coefficient, 0.3": both_ways, "split trigger, best phrase, 0.5": phrases,
    "BM25 on trigger and text + RRF (memory's)": bm25, f"in use: request with request + what is asked for, {FIT}": USED}


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--out", type=Path)
    a = p.parse_args()
    out, retrieve = {}, X.retrieve
    try:
        for name, f in CANDIDATES.items():
            if f is bm25:
                X.retrieve = f
            else:
                X.similarity = f
            out[name] = {s: R.measure(R.ask(s, "active")) for s in R.SETS}
            X.similarity, X.retrieve = USED, retrieve
            print(name, *(f"\n   {s:8} hit {m['counts']['hit']}/{m['counts']['need']}  false {m['counts']['false']}/"
                          f"{m['counts']['need_none']}  recall {m['recall']}  precision {m['precision']}  lessons {m['lessons']}  "
                          f"tokens {m['tokens']}  p95 {m['ms_p95']} ms" for s, m in out[name].items()))
    finally:
        X.similarity, X.retrieve = USED, retrieve
    if a.out:
        a.out.write_text(json.dumps(out, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
