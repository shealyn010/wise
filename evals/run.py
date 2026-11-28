"""Run Wisp scenarios and write metrics.json + report.md.

    .venv\\Scripts\\python -m evals.run --brain demo --set smoke
    .venv\\Scripts\\python -m evals.run --brain local --set all         # llama-server on 127.0.0.1:8080
    .venv\\Scripts\\python -m evals.run --brain routed --set all        # DeepSeek planner + local executor

--brain: demo | local | deepseek | routed | env (whatever WISP_* environment variables configure)
--set:   smoke | all | comma-separated scenario names (files in evals/scenarios/)
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import datetime
from pathlib import Path

from .harness import load_scenarios, run_all
from .report import markdown

OUT = Path(__file__).resolve().parent / "out"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Wisp scenario evals")
    ap.add_argument("--brain", default="demo", choices=["demo", "local", "deepseek", "routed", "env"])
    ap.add_argument("--set", default="smoke", help="smoke | all | name1,name2")
    ap.add_argument("--out", type=Path, default=OUT)
    args = ap.parse_args(argv)
    sys.stdout.reconfigure(encoding="utf-8")

    scenarios = load_scenarios(args.set)
    print(f"Running {len(scenarios)} scenario(s) with brain={args.brain} …")
    data = asyncio.run(run_all(scenarios, args.brain))
    out = args.out / f"{datetime.now():%Y%m%d-%H%M%S}-{args.brain}"
    out.mkdir(parents=True, exist_ok=True)
    (out / "metrics.json").write_text(json.dumps(data, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    (out / "report.md").write_text(markdown(data), encoding="utf-8")
    for r in data["scenarios"]:
        mark = "PASS" if r["passed"] else "FAIL"
        print(f"  [{mark}] {r['name']:<24} {r.get('error') or ''}")
    s = data["summary"]
    print(f"{s['passed']}/{s['scenarios']} passed · report: {out / 'report.md'}")
    return 0 if s["passed"] == s["scenarios"] else 1


if __name__ == "__main__":
    sys.exit(main())
