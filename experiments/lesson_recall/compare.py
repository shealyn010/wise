"""The candidates, on data with known labels. Offline; nothing in wisp/ imports this. See README.md.

    .venv/Scripts/python experiments/lesson_recall/compare.py tune  VECTORS.json            old sets only: pick parameters
    .venv/Scripts/python experiments/lesson_recall/compare.py final VECTORS.json --out F    new held-out set, frozen parameters

Rule for picking, fixed before the new set was opened: the highest recall on the old sets with at most 5% false triggers.
"""
from __future__ import annotations

import argparse
import itertools
import json
import sys
import time
import tracemalloc
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))
from evals.lessons import retrieval as R  # noqa: E402
from wisp import experience as X  # noqa: E402
from wisp.lesson_match import FIT, asks_for, fit  # noqa: E402
from wisp.memory import recall  # noqa: E402

FALSE_MAX = 0.05


def load(path: Path, variants: Path) -> dict:
    d = json.loads(path.read_text(encoding="utf-8"))
    v = json.loads(variants.read_text(encoding="utf-8"))["variants"]
    d["lessons"] = [{**x, "variants": v.get(x["id"], []), "untrusted": 0} for x in d["lessons"]]
    return d


PROMPT = "v1"  # did better than v2 on the old sets


def old_sets(prompt: str = "") -> list[dict]:
    return [load(R.SETS[n], HERE / f"variants_old_{n}_{prompt or PROMPT}.json") for n in R.SETS]


def new_set(labels: str, writer: str = "v1") -> dict:
    """The new held-out set. Two models labelled it: "first" (Sonnet) wrote the queries,
    "second" (Opus) was given them without labels; "agreed" keeps the queries where both name the same lessons as relevant."""
    d = load(HERE / "heldout2.json", HERE / f"variants_heldout2_{writer}.json")
    if labels != "first":
        other = {x["n"]: x for x in json.loads((HERE / "heldout2_second_labels.json").read_text(encoding="utf-8"))}
        same = [set(q["relevant"]) == set(other[n]["relevant"]) for n, q in enumerate(d["queries"])]
        if labels == "second":
            d["queries"] = [{**q, "relevant": other[n]["relevant"], "ok": other[n]["ok"]} for n, q in enumerate(d["queries"])]
        else:
            d["queries"] = [{**q, "ok": sorted({*q["ok"], *other[n]["ok"]} - set(q["relevant"]))}
                            for n, q in enumerate(d["queries"]) if same[n]]
    return d


def texts(sets) -> list[str]:
    out = [q["ask"] for d in sets for q in d["queries"]]
    out += [t for d in sets for x in d["lessons"] for t in (x["asked"], x["trigger"], x["text"], *x["variants"])]
    return list(dict.fromkeys(t for t in out if t.strip()))


# -- scores: 0 = don't show -----------------------------------------------------------------------------------------
class Scorer:
    def __init__(self, vectors: dict):
        self.v = vectors

    def cos(self, a: str, b: str) -> float:
        x, y = self.v.get(a), self.v.get(b)
        return sum(map(float.__mul__, x, y)) if x and y else 0.0

    @staticmethod
    def clash(q: str, x: dict) -> bool:
        a, b = asks_for(q), asks_for(x["asked"])
        return bool(a and b and not a & b)

    def words(self, q, x, t=FIT):
        s = X.similarity(q, x)
        return s if s >= t else 0.0

    def words_variants(self, q, x, t):
        """The rule in use, also against each phrasing written beforehand."""
        s = max([fit(q, v, x["trigger"]) for v in x["variants"]], default=0.0)
        return max(self.words(q, x), s if s >= t else 0.0)

    def sem(self, q, x, t, fields=("asked",), intent=False):
        if intent and self.clash(q, x):
            return 0.0
        s = max((self.cos(q, y) for f in fields for y in (x[f] if f == "variants" else [x[f]])), default=0.0)
        return s if s >= t else 0.0

    def hybrid(self, q, x, t, fields=("asked",)):
        """Shown when the words fit, or the meaning does and they don't ask for different things."""
        w, s = self.words(q, x), self.sem(q, x, t, fields, intent=True)
        return w + s if w and s else max(w and w * .9, s)


def ask(sets, score) -> list[dict]:
    rows = []
    for d in sets:
        for q in d["queries"]:
            t = time.perf_counter()
            got = sorted(((s, i, x) for i, x in enumerate(d["lessons"]) if (s := score(q["ask"], x)) > 0),
                         key=lambda r: (-r[0], r[1]))[:X.TOP_K]
            ms = (time.perf_counter() - t) * 1000
            got = [x for _, _, x in got]
            rows.append({**q, "got": [x["id"] for x in got], "ms": ms, "tokens": recall.tokens(X.block(got))})
    return rows


AV, ATV = ("asked", "variants"), ("asked", "trigger", "variants")
STEPS = [round(0.70 + i * .01, 2) for i in range(27)]


def methods(s: Scorer) -> dict:
    """name -> {parameter: scoring function}"""
    return {
        "1 in use now": {FIT: s.words},
        "2 words + written phrasings": {t: (lambda q, x, t=t: s.words_variants(q, x, t)) for t in (.35, .4, .45, .5, .55, .6, .7, .8, .9, 1.0)},
        "3a meaning, request only": {t: (lambda q, x, t=t: s.sem(q, x, t)) for t in STEPS},
        "3b meaning, request + phrasings": {t: (lambda q, x, t=t: s.sem(q, x, t, AV)) for t in STEPS},
        "3c meaning, request + trigger + phrasings": {t: (lambda q, x, t=t: s.sem(q, x, t, ATV)) for t in STEPS},
        "4a words or meaning, intent filter": {t: (lambda q, x, t=t: s.hybrid(q, x, t)) for t in STEPS},
        "4b same, with phrasings": {t: (lambda q, x, t=t: s.hybrid(q, x, t, AV)) for t in STEPS},
    }


def ranked(sets, score) -> dict:
    """Is the right lesson on top when nothing is held back? Tells a bad order from a bad threshold."""
    top, best = {}, []
    for d in sets:
        for q in d["queries"]:
            s = sorted(((score(q["ask"], x), x["id"]) for x in d["lessons"]), reverse=True)
            if q["relevant"]:
                k = top.setdefault(q["kind"], [0, 0, 0])
                k[0] += s[0][1] in q["relevant"]
                k[1] += any(i in q["relevant"] for _, i in s[:X.TOP_K])
                k[2] += 1
            best.append((round(s[0][0], 3), bool(q["relevant"]), q["kind"]))
    return {"first / in top 3 / of": top, "top_scores": best}


def final(s: Scorer, frozen: dict, cost: dict) -> dict:
    out = {"encoder_cost": cost, "methods": {}}
    d = new_set("first")
    tracemalloc.start()
    ask([d], s.words)
    out["memory_kb_in_use_now"] = round(tracemalloc.get_traced_memory()[1] / 1024)  # caches included, first use
    tracemalloc.stop()
    options = methods(s)
    for name, c in frozen["chosen"].items():
        score = options[name][c["parameter"]]
        out["methods"][name] = {"parameter": c["parameter"], **{k: R.measure(ask([new_set(k)], score)) for k in ("first", "second", "agreed")}}
        out["methods"][name]["shown"] = {q["ask"]: q["got"] for q in ask([new_set("first")], score)}
    # Not a way to choose: the best each method could do here with a threshold picked afterwards, at equal false triggers.
    out["hindsight_at_most_4_false"] = {}
    for name, tries in options.items():
        got = [(m["counts"]["hit"], m["right_by_kind"]["paraphrase"], t) for t, f in tries.items()
               if (m := R.measure(ask([d], f)))["counts"]["false"] <= 4]
        out["hindsight_at_most_4_false"][name] = max(got) if got else None
    for name, f in (("request only", ("asked",)), ("request + phrasings", AV)):
        out.setdefault("order_without_threshold", {})[name] = ranked([new_set("agreed")], lambda q, x, f=f: s.sem(q, x, 0.0, f))
    return out


def line(m: dict) -> str:
    c = m["counts"]
    return (f"recall {m['recall']:.3f}  hit {c['hit']}/{c['need']}  precision {m['precision']:.3f}  false {c['false']}/{c['need_none']}"
            f"  lessons {m['lessons']:.2f}  tokens {m['tokens']:.1f}  {m['right_by_kind']}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("what", choices=("texts", "tune", "final"))
    ap.add_argument("vectors", type=Path)
    ap.add_argument("--out", type=Path)
    ap.add_argument("--prompt", default=PROMPT)
    ap.add_argument("--new", action="store_true", help="with texts: the new held-out set")
    a = ap.parse_args()
    if a.what == "texts":
        a.vectors.write_text(json.dumps(texts([new_set("first")] if a.new else old_sets(a.prompt)), ensure_ascii=False), encoding="utf-8")
        return 0
    got = json.loads(a.vectors.read_text(encoding="utf-8"))
    s = Scorer(got["vectors"])
    if a.what == "final":
        res = final(s, json.loads((HERE / "frozen.json").read_text(encoding="utf-8")), got["cost"])
        for name, m in res["methods"].items():
            print(name, f"[{m['parameter']}]", *(f"\n   {k:7}{line(m[k])}" for k in ("first", "second", "agreed")))
        for name, r in res["order_without_threshold"].items():
            print(name, r["first / in top 3 / of"])
        if a.out:
            a.out.write_text(json.dumps(res, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")
        return 0
    sets, chosen = old_sets(a.prompt), {}
    for name, options in methods(s).items():
        tried = {t: R.measure(ask(sets, f)) for t, f in options.items()}
        fair = {t: m for t, m in tried.items() if m["false_trigger"] <= FALSE_MAX}
        t = max(fair, key=lambda t: (fair[t]["recall"], fair[t]["precision"], t)) if fair else max(tried)
        chosen[name] = {"parameter": t, "old_sets": tried[t]}
        print(f"{name}  [{t}]\n   {line(tried[t])}")
        for u, m in itertools.islice(((u, m) for u, m in tried.items() if abs(u - t) in (.01, .02, .05)), 4) if len(tried) > 1 else ():
            print(f"      {u}: recall {m['recall']:.3f} precision {m['precision']:.3f} false {m['false_trigger']:.3f}")
    if a.out:
        a.out.write_text(json.dumps({"prompt": a.prompt, "chosen": chosen}, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
