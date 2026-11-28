"""Merge several metrics.json files (e.g. one per scenario run in parallel) into one report.

    .venv\Scripts\python -m evals.merge evals/out/<dir1> evals/out/<dir2> ... --out evals/out/<merged>
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .harness import summarize
from .report import markdown


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("runs", nargs="+", type=Path)
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args(argv)
    sys.stdout.reconfigure(encoding="utf-8")
    parts = [json.loads((d / "metrics.json").read_text(encoding="utf-8")) for d in args.runs]
    scenarios = sorted((s for p in parts for s in p["scenarios"]), key=lambda s: s["name"])
    data = {"brain": parts[0]["brain"], "brain_label": parts[0]["brain_label"],
            "started": min(p["started"] for p in parts), "scenarios": scenarios, "summary": summarize(scenarios)}
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "metrics.json").write_text(json.dumps(data, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    (args.out / "report.md").write_text(markdown(data), encoding="utf-8")
    s = data["summary"]
    print(f"{s['passed']}/{s['scenarios']} passed · {args.out / 'report.md'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
