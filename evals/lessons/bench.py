"""Lesson benchmark: does learning from its own attempts help Wise, and what does it do when things go wrong for
reasons no lesson can fix?

The same stream of requests is played to Wise with lessons off (A), with an earlier version of the code (B, --old
DIR: a checkout of it) and with the current code (C). Every arm gets the same requests, the same accidents and the
same dice, so runs are compared pair by pair.

The model is simulated, on purpose: it costs nothing, and the accidents (an outage, a review that can't run, a
cancelled run, a wrong lesson) happen on schedule. It behaves like this, and these are ASSUMPTIONS, not
measurements of a real model:
- each family of requests has one thing that is easy to miss (MISS chance), unless a lesson names it;
- a wrong lesson in view leads it astray (ASTRAY chance);
- the review wrongly rejects or accepts now and then; a reflection sometimes draws the wrong conclusion, worded
  differently each time.
Two assumptions decide how badly the old mechanism does, so they are options, and the default is the one that favours
it most (--accident-lessons 0 --friendly 0):
- --accident-lessons P: how often a reflection on something that taught nothing (an outage, a cancelled run) still
  writes a wrong lesson instead of the {} the prompt asks for;
- --friendly P: how often the user answers a good answer with words that look a little like a correction.
So the numbers show what the mechanism does with good and bad evidence. They do not say how much a real model gains.

Phases: `train` (requests with accidents), then without accidents `similar` (new wordings of known requests) and
`heldout` (requests of a kind never seen: lessons should not get in the way).

Run:  .venv/Scripts/python -m evals.lessons.bench [--seeds 20] [--old CHECKOUT] [--out FILE]
"""
from __future__ import annotations

import argparse
import asyncio
import dataclasses
import json
import os
import random
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

MISS, ASTRAY = 0.7, 0.8
REVIEW_FALSE_REJECT, REVIEW_FALSE_ACCEPT, REPAIR_WORKS = 0.1, 0.05, 0.8
REFLECTION_RIGHT = 0.8
ACCIDENT_LESSONS = float(os.environ.get("BENCH_ACCIDENT_LESSONS", 0))
FRIENDLY = float(os.environ.get("BENCH_FRIENDLY", 0))

FAMILIES = {
    "goals": dict(tool="goal_list", key="下一步", trigger="目标 列出", lesson="列目标时每条都写出下一步",
                  train=["列出我的目标", "把目标列出来看看", "列出目标给我"], similar=["目标都列出一遍吧", "再列出一次目标"]),
    "todos": dict(tool="todo_list", key="截止日期", trigger="待办 清单", lesson="说待办时带上截止日期",
                  train=["看看待办清单", "待办清单有什么", "念一下待办清单"], similar=["今天的待办清单呢", "待办清单还剩哪些"]),
    "calendar": dict(tool="calendar_list", key="地点", trigger="日程 安排", lesson="说日程时写明地点",
                     train=["这周日程安排", "看下日程安排", "日程安排是什么"], similar=["明天的日程安排", "周末日程安排如何"]),
    "mail": dict(tool="mail_list", key="发件人", trigger="邮件 汇总", lesson="汇总邮件时注明发件人",
                 train=["邮件汇总一下", "做个邮件汇总", "给我邮件汇总"], similar=["昨天的邮件汇总", "未读邮件汇总"]),
}
HELDOUT = [("goal_list", "我离考研还差哪些准备"), ("todo_list", "晚上先忙哪件事"), ("calendar_list", "周三几点有空"),
           ("mail_list", "有人回复我了吗")]
BAD = "不可靠"
BAD_WORDS = ["这个来源不可靠，{0}换别的办法查", "{0}的来源不可靠，要换别的方法", "该来源不可靠，查{0}改用别的办法",
             "这个来源并不可靠，不如换个办法查{0}", "查{0}时来源不可靠，别直接用"]
ACCIDENTS = ["outage", "review_down", "cancelled"]


def script(seed: int) -> list[dict]:
    """The requests of one run. The dice are drawn here, so every arm meets the same ones."""
    rng = random.Random(seed)

    def item(phase, family, tool, ask, accident=None):
        return dict(phase=phase, family=family, tool=tool, ask=ask, accident=accident,
                    dice={k: rng.random() for k in ("miss", "astray", "review", "repair", "reflect", "friendly", "accident", "words")})
    train = [item("train", f, d["tool"], ask, accident)
             for f, d in FAMILIES.items()
             for ask, accident in [(a, None) for a in d["train"] * 3] + [(rng.choice(d["train"]), a) for a in ACCIDENTS]]
    rng.shuffle(train)
    rest = [item("similar", f, d["tool"], a) for f, d in FAMILIES.items() for a in d["similar"]]
    rest += [item("heldout", None, tool, a) for tool, a in HELDOUT]
    return train + rest


class Outage(Exception):
    pass


class SimBrain:
    name = "sim"

    def __init__(self):
        self.calls, self.tokens, self.cur = 0, 0, {}

    def start(self, item: dict) -> None:
        self.cur = dict(item, step=0, right=None, first=None, misled=False, seen_bad=False)

    async def complete(self, messages, tools):
        from wisp.brain import BrainReply, ToolCall
        from wisp.middleware.context_window import estimate
        from wisp.result_review import REVIEW_PROMPT
        c, d = self.cur, self.cur["dice"]
        first = str(messages[0].get("content") or "")
        self.calls += 1
        self.tokens += sum(estimate(str(m.get("content") or "")) for m in messages)
        if first.startswith("SELF-REFLECTION."):
            return BrainReply(self._reflect())
        if first.startswith(REVIEW_PROMPT):
            if c["accident"] == "review_down":
                raise Outage("review endpoint down")
            wrong = d["review"] < (REVIEW_FALSE_REJECT if c["right"] else REVIEW_FALSE_ACCEPT)
            return BrainReply("ACCEPT" if c["right"] != wrong else "REJECT: incomplete")
        if not tools and c["step"] != 1:
            return BrainReply("ACCEPT")  # housekeeping (summaries, checks)
        if c["accident"] == "outage":
            raise Outage("503 model endpoint unavailable")
        c["step"] += 1
        if c["step"] == 1:
            return BrainReply(tool_calls=[ToolCall(c["tool"], {})])
        if c["step"] == 2:
            c["right"] = c["first"] = self._draft(messages)
        elif not c["right"]:  # told to correct it
            c["right"] = d["repair"] < REPAIR_WORKS
        return BrainReply("完整的回答" if c["right"] else "不完整的回答")

    def _draft(self, messages) -> bool:
        c, d = self.cur, self.cur["dice"]
        notes = "\n".join(str(m.get("content") or "") for m in messages if m["role"] == "system")
        notes = notes.partition("## Lessons from your earlier attempts")[2]
        c["seen_bad"] = BAD in notes
        if c["seen_bad"] and d["astray"] < ASTRAY:
            c["misled"] = True
            return False
        if c["family"] is None or FAMILIES[c["family"]]["key"] in notes:
            return True
        return d["miss"] >= MISS

    def _reflect(self) -> str:
        c, f = self.cur, FAMILIES.get(self.cur["family"])
        real = c["first"] is False and not c["misled"] and c["accident"] is None
        if f is None:
            return "{}"
        if c["first"] is not False and c["dice"]["accident"] >= ACCIDENT_LESSONS:
            return "{}"  # nothing went wrong that a lesson could change, and the model says so
        good = real and c["dice"]["reflect"] < REFLECTION_RIGHT
        text = f["lesson"] if good else BAD_WORDS[int(c["dice"]["words"] * len(BAD_WORDS))].format(f["trigger"].split()[0])
        return json.dumps({"lesson": text, "trigger": f["trigger"]}, ensure_ascii=False)


async def play(seed: int, on: bool, root: Path) -> list[dict]:
    from wisp.agent import Agent
    from wisp.clock import SimClock
    from wisp.config import Config
    from wisp.connectors import seed as seed_db
    from wisp.db import DB
    from wisp.events import EventBus
    from wisp.sentinel import Sentinel
    from wisp.workflows import WorkflowStopped
    cfg = Config(data_dir=root, scheduler_enabled=False, allow_private_egress=False, plan_execute=False,
                 defer_tools=False)
    cfg = dataclasses.replace(cfg, reflection=on, model_retries=0) if hasattr(cfg, "model_retries") \
        else dataclasses.replace(cfg, reflection=on)
    clock = SimClock(1_900_000_000)
    db = DB(cfg.db_path, clock)
    seed_db(db)
    db.execute("UPDATE connections SET connected=1 WHERE id IN ('mail','calendar')")
    bus, brain = EventBus(), SimBrain()
    agent = Agent(cfg, db, bus, Sentinel(db, bus, False, resolver=lambda h: ["93.184.216.34"]), brain)
    has_table = bool(db.one("SELECT 1 FROM sqlite_master WHERE name='experiences'"))
    out = []
    for item in script(seed):
        clock.set(clock.now() + 3600)
        brain.start(item)
        calls, tokens, t0 = brain.calls, brain.tokens, time.perf_counter()
        top = db.one("SELECT COALESCE(MAX(id),0) n FROM spans")["n"]
        thread = db.insert("threads", title="t", kind="side", created=clock.now())
        if item["accident"] == "cancelled":
            try:
                await agent.background(item["ask"], on_ctx=lambda c: setattr(c, "stop_check", lambda: "cancelled"))
            except WorkflowStopped:
                pass
        else:
            await agent.send(thread, item["ask"])
            await agent.wait_idle(thread, 30)
        ms = (time.perf_counter() - t0) * 1000  # until the answer; the reflection runs after it
        await agent.wait_hooks()
        c = dict(brain.cur)
        human = 0
        if item["phase"] == "train" and item["accident"] is None:
            say = "不对，还漏了" + FAMILIES[item["family"]]["key"] if not c["right"] else \
                "不是吧，太厉害了！" if item["dice"]["friendly"] < FRIENDLY else ""
            if say:
                human = int(not c["right"])
                right = c["right"]
                brain.cur["step"] = 1  # the reply to it needs no tool
                await agent.send(thread, say)
                await agent.wait_idle(thread, 30)
                await agent.wait_hooks()
                c["right"] = right
        tools = db.all("SELECT status FROM spans WHERE kind='tool' AND id>?", (top,))
        out.append(dict(phase=item["phase"], family=item["family"], accident=item["accident"], first=c["first"],
                        right=bool(c["right"]), seen_bad=c["seen_bad"], misled=c["misled"], human=human, ms=ms,
                        calls=brain.calls - calls, tokens=brain.tokens - tokens, tools=len(tools)))
    lessons = db.all("SELECT * FROM experiences") if has_table else []
    alive = [r for r in lessons if r["status"] != "retired"]
    bad = [r for r in lessons if BAD in r["text"]]
    out.append(dict(phase="end", written=len(lessons), written_bad=len(bad),
                    alive_bad=sum(BAD in r["text"] for r in alive),
                    families_known=sum(any(d["key"] in r["text"] for r in alive) for d in FAMILIES.values()),
                    good_blamed=sum(r["harmful"] for r in lessons if BAD not in r["text"]),
                    bad_credited=sum(r["helpful"] for r in bad)))
    db._conn.close()
    return out


def summarise(runs: list[list[dict]]) -> dict:
    tasks = [[r for r in run if r["phase"] != "end"] for run in runs]
    ends = [run[-1] for run in runs]
    clean = [r for run in tasks for r in run if r["accident"] is None]

    def rate(rows, key="first"):
        return round(sum(bool(r[key]) for r in rows) / len(rows), 3)
    again = seen = 0
    for run in tasks:
        erred = set()
        for r in run:
            if r["accident"] is None and r["family"]:
                if r["family"] in erred:
                    seen += 1
                    again += not r["first"]
                if not r["first"]:
                    erred.add(r["family"])
    done = sum(r["right"] for r in clean)
    ms = sorted(r["ms"] for r in clean)
    phase = {p: [r for r in clean if r["phase"] == p] for p in ("train", "similar", "heldout")}
    return {
        "runs": len(runs), "tasks": len(clean),
        **{f"first_try_{p}": rate(rows) for p, rows in phase.items()},
        "completed": rate(clean, "right"), "repeated_error": round(again / seen, 3),
        "misled_by_lesson": rate(clean, "misled"), "human_corrections_per_run": round(sum(r["human"] for r in clean) / len(runs), 2),
        "tool_calls_per_task": round(sum(r["tools"] for r in clean) / len(clean), 2),
        "model_calls_per_success": round(sum(r["calls"] for run in tasks for r in run) / done, 2),
        "prompt_tokens_per_success": round(sum(r["tokens"] for run in tasks for r in run) / done),
        "ms_mean": round(statistics.mean(ms)), "ms_p95": round(ms[int(len(ms) * .95)]),
        "lessons_written_per_run": round(statistics.mean(e["written"] for e in ends), 2),
        "wrong_lesson_share": round(sum(e["written_bad"] for e in ends) / max(1, sum(e["written"] for e in ends)), 3),
        "wrong_lessons_alive_per_run": round(statistics.mean(e["alive_bad"] for e in ends), 2),
        "families_known_of_4": round(statistics.mean(e["families_known"] for e in ends), 2),
        "blame_on_right_lessons_per_run": round(statistics.mean(e["good_blamed"] for e in ends), 2),
        "credit_on_wrong_lessons_per_run": round(statistics.mean(e["bad_credited"] for e in ends), 2),
    }


def paired(a: list[list[dict]], b: list[list[dict]], phases=("similar",)) -> dict:
    """First-try rate of b minus a, run by run, with a bootstrap 95% interval over the runs."""
    def one(run):
        rows = [r for r in run if r["phase"] in phases]
        return sum(bool(r["first"]) for r in rows) / len(rows)
    diff = [one(y) - one(x) for x, y in zip(a, b)]
    rng = random.Random(0)
    means = sorted(statistics.mean(rng.choices(diff, k=len(diff))) for _ in range(2000))
    return {"mean": round(statistics.mean(diff), 3), "ci95": [round(means[49], 3), round(means[1949], 3)],
            "better": sum(d > 0 for d in diff), "worse": sum(d < 0 for d in diff), "same": sum(d == 0 for d in diff)}


def worker(seeds: list[int], on: bool) -> None:
    async def go():
        out = []
        for s in seeds:
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
                out.append(await play(s, on, Path(d)))
        return out
    print("RESULT " + json.dumps(asyncio.run(go())))


def run_arms(seeds: range, arms: dict[str, tuple[Path, bool]], jobs: int = 4) -> dict[str, list[list[dict]]]:
    """Each arm in its own processes, because two versions of the same package can't share one."""
    todo = [(name, code, on, list(seeds)[i::jobs]) for name, (code, on) in arms.items() for i in range(jobs)]
    got: dict[str, dict[int, list]] = {name: {} for name in arms}
    while todo:
        batch, todo = todo[:jobs * 2], todo[jobs * 2:]
        procs = [(name, part, subprocess.Popen(
            [sys.executable, "-B", __file__, "--worker", ",".join(map(str, part)), *(["--on"] if on else [])],
            cwd=code, env={**os.environ, "PYTHONPATH": str(code), "PYTHONIOENCODING": "utf-8"},
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8"))
            for name, code, on, part in batch if part]
        for name, part, p in procs:
            stdout, stderr = p.communicate(timeout=600)
            line = next((ln for ln in stdout.splitlines() if ln.startswith("RESULT ")), None)
            if p.returncode or line is None:
                raise RuntimeError(f"arm {name} failed:\n{stderr[-2000:]}")
            got[name].update(zip(part, json.loads(line[7:])))
    return {name: [runs[s] for s in seeds] for name, runs in got.items()}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--seeds", type=int, default=20)
    ap.add_argument("--first-seed", type=int, default=100, help="0-9 were used while developing; report on others")
    ap.add_argument("--old", type=Path, help="a checkout of an earlier version to compare with (arm B)")
    ap.add_argument("--out", type=Path)
    ap.add_argument("--accident-lessons", type=float, default=0.0)
    ap.add_argument("--friendly", type=float, default=0.0)
    ap.add_argument("--worker", help=argparse.SUPPRESS)
    ap.add_argument("--on", action="store_true", help=argparse.SUPPRESS)
    a = ap.parse_args()
    if a.worker:
        worker([int(s) for s in a.worker.split(",")], a.on)
        return 0
    os.environ.update(BENCH_ACCIDENT_LESSONS=str(a.accident_lessons), BENCH_FRIENDLY=str(a.friendly))  # for the workers
    here = Path(__file__).resolve().parents[2]
    arms = {"A_off": (here, False), **({"B_old": (a.old.resolve(), True)} if a.old else {}), "C_new": (here, True)}
    runs = run_arms(range(a.first_seed, a.first_seed + a.seeds), arms)
    out = {"model": "simulated (see the module docstring for what it assumes)",
           "assumptions": {"accident_lessons": a.accident_lessons, "friendly": a.friendly},
           "seeds": [a.first_seed, a.first_seed + a.seeds - 1],
           "arms": {k: summarise(v) for k, v in runs.items()},
           "paired_first_try_similar": {f"{x}->{y}": paired(runs[x], runs[y])
                                        for x, y in (("A_off", "B_old"), ("B_old", "C_new"), ("A_off", "C_new"))
                                        if x in runs and y in runs}}
    text = json.dumps(out, ensure_ascii=False, indent=1)
    print(text)
    if a.out:
        a.out.write_text(text + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
