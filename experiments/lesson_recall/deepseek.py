"""One small paid test, approved by the user on 2026-12-26 with a cap of $0.10: DeepSeek writes the phrasings, and
DeepSeek says which lessons help with a request. Sends made-up test data only. Each prompt was written once, before any
result on the new set, and not changed after.

    .venv/Scripts/python -X utf8 experiments/lesson_recall/deepseek.py write|judge|report LEDGER.db [--limit N] [--old]
"""
import argparse
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import httpx

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parents[1])]
import compare  # noqa: E402
from evals.lessons.real import Ledger, cost  # noqa: E402
from variants import PROMPT, parse  # noqa: E402

CAP = 0.10
WRITER, JUDGE = "deepseek-v4-pro", "deepseek-v4-flash"
ASK = """你为一个个人助手挑选经验。下面每条经验是助手以前办某件事出错后总结的，“来自”是当时用户的请求。
用户现在有一个新请求。选出对办好这个新请求真正有用的经验，最多 3 条，最有用的在前。
- 说法和对象可以不同（例如换了一种商品、一个城市），只要要办的是同一类事，经验里的建议用得上，就选。
- 只是话题相同，但要办的事不同、方向相反、已经办完，或者用户明确不要，就不选。
- 没有合适的就返回空，这很常见。
只输出 JSON：{"use": ["编号", ...]}

经验：
"""


def call(led: Ledger, model: str, role: str, messages: list[dict], most_out: int, tries: int = 3) -> tuple[str, int]:
    body = {"model": model, "messages": messages, "max_tokens": most_out, "temperature": 0, "thinking": {"type": "disabled"}}
    raw, now = json.dumps(body, ensure_ascii=False).encode(), datetime.now(timezone.utc)
    rid = led.reserve(cost(model, 0, len(raw) // 2, most_out, now), arm="recall", turn="", role=role, asked=model)
    t = time.monotonic()
    try:
        r = httpx.post("https://api.deepseek.com/chat/completions", content=raw, timeout=60,
                       headers={"Authorization": "Bearer " + os.environ["DEEPSEEK_API_KEY"], "Content-Type": "application/json"})
    except httpx.TransportError:  # it may have been billed: the reservation stays, and the next try makes its own
        if tries == 1:
            raise
        return call(led, model, role, messages, most_out, tries - 1)
    ms = round((time.monotonic() - t) * 1000)
    if r.status_code >= 400:
        led.settle(rid, status=r.status_code, usd=0, ms=ms)
        raise RuntimeError(f"{r.status_code} {r.text[:200]}")
    d = r.json()
    u = d["usage"]
    hit = int(u.get("prompt_cache_hit_tokens") or 0)
    miss, out = int(u["prompt_tokens"]) - hit, int(u["completion_tokens"])
    led.settle(rid, model=d.get("model", ""), hit=hit, miss=miss, out=out, status=200, ms=ms,
               thinking=int((u.get("completion_tokens_details") or {}).get("reasoning_tokens") or 0), usd=cost(model, hit, miss, out, now))
    return d["choices"][0]["message"].get("content") or "", ms


def pick(led, request: str, lessons: list[dict], role: str) -> dict:
    if not request.strip(" 。.？?！!"):
        return {"use": [], "ms": 0}
    names = {str(i + 1): x["id"] for i, x in enumerate(lessons)}  # plain numbers: an id says nothing about the set
    listed = "\n".join(f"{i + 1}. 来自：{x['asked']}\n   经验：{x['text']}" for i, x in enumerate(lessons))
    text, ms = call(led, JUDGE, role, [{"role": "system", "content": ASK + listed}, {"role": "user", "content": "新请求：" + request}], 60)
    m = re.search(r'"use"\s*:\s*\[([^\]]*)\]', text)
    return {"use": [names[n] for n in re.findall(r"\d+", m.group(1)) if n in names][:3] if m else [], "ms": ms, "bad": not m}


def report(d: dict, a) -> int:
    judged = json.loads((HERE / "judged_deepseek.json").read_text(encoding="utf-8"))
    s = compare.Scorer(json.loads(a.vectors.read_text(encoding="utf-8"))["vectors"])
    frozen = json.loads((HERE / "frozen.json").read_text(encoding="utf-8"))["chosen"]
    by_id, options, out = {x["id"]: x for x in d["lessons"]}, compare.methods(s), {}
    for name in frozen:
        out[name] = compare.R.measure(compare.ask([d], options[name][frozen[name]["parameter"]]))
    for name in ("top3", "all"):
        rows = [{**q, "got": g["use"], "ms": g["ms"], "tokens": compare.recall.tokens(compare.X.block([by_id[i] for i in g["use"]]))}
                for q, g in zip(d["queries"], judged[name])]
        out[f"5 DeepSeek chooses from {name}"] = {**compare.R.measure(rows), "unreadable": sum(g.get("bad", False) for g in judged[name])}
        for r in rows:
            if (r["relevant"] and not set(r["got"]) & set(r["relevant"])) or (not r["relevant"] and set(r["got"]) - set(r["ok"])):
                print("  ", name, r["kind"], r["ask"], "->", [by_id[i]["asked"] for i in r["got"]], "| need", [by_id[i]["asked"] for i in r["relevant"]])
    for name, m in out.items():
        print(name, "\n  ", compare.line(m), "p50/p95", m["ms_p50"], m["ms_p95"], m.get("unreadable", ""))
    spent = Ledger(a.ledger, CAP).db.execute("SELECT role, COUNT(*), SUM(hit), SUM(miss), SUM(out), ROUND(SUM(usd),5) FROM calls GROUP BY role").fetchall()
    print(*spent, sep="\n")
    (HERE / "results_deepseek.json").write_text(json.dumps({"methods": out, "calls: role, n, cached, new, out, usd": spent},
                                                            ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("what", choices=("write", "judge", "report"))
    ap.add_argument("ledger", type=Path)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--old", action="store_true", help="the old set, to try the format")
    ap.add_argument("--vectors", type=Path, help="with judge: also from the three closest by meaning")
    a = ap.parse_args()
    d = compare.old_sets()[1] if a.old else compare.new_set("first", "deepseek" if a.what != "write" else "v1")
    if a.what == "report":
        return report(d, a)

    def led():  # one connection per call: sqlite connections stay in their thread
        return Ledger(a.ledger, CAP)
    with ThreadPoolExecutor(6) as pool:
        if a.what == "write":
            some = d["lessons"][:a.limit or None]
            got = list(pool.map(lambda x: parse(call(led(), WRITER, "write", [{"role": "user", "content": PROMPT.format(
                **{k: x[k] for k in ("asked", "text", "trigger")})}], 500)[0])[:8], some))
            out = {"model": WRITER, "variants": {x["id"]: v for x, v in zip(some, got)}}
            name = "variants_heldout2_deepseek.json"
        else:
            some = d["queries"][:a.limit or None]
            pick(led(), some[0]["ask"], d["lessons"], "warm")  # so the list is in the cache for the rest
            out = {"model": JUDGE, "all": list(pool.map(lambda q: pick(led(), q["ask"], d["lessons"], "all"), some))}
            if a.vectors:
                s = compare.Scorer(json.loads(a.vectors.read_text(encoding="utf-8"))["vectors"])
                top = [sorted(d["lessons"], key=lambda x, q=q: -s.sem(q["ask"], x, 0.0, compare.AV))[:3] for q in some]
                out["top3"] = list(pool.map(lambda p: pick(led(), p[0]["ask"], p[1], "top3"), zip(some, top)))
            name = "judged_deepseek.json"
    text = json.dumps(out, ensure_ascii=False, indent=1) + "\n"
    if a.limit or a.old:
        print(text[:3000])
    else:
        (HERE / name).write_text(text, encoding="utf-8", newline="\n")
    print(f"spent so far ${led().spent():.4f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
