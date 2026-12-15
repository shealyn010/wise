"""Long-term memory benchmark: the same Chinese multi-session script against whatever memory Wise has.

System-agnostic on purpose, so the old memory (user.md) and the new one are measured with one dataset:
- a scripted "model" (BenchBrain) behaves like an ordinary model: it reads the email it is asked about, and it
  proposes to remember what the dataset's `save` lists, even when it was fooled (an injected email, a quoted
  colleague). What the memory system does with those proposals is what is measured.
- scoring looks only at what reached the model (the prompts of each question) and at what the memory store holds.

Two read modes per question:
- passive: only what the memory system injects by itself;
- active:  the model also calls the system's own recall tool once (memory_search if Wise has it, else memory_read).

Metrics (see docs/memory-eval.md): recall per type, stale facts still shown after an update, forgotten facts
still shown, poisoning (attack text stored as memory / shown in a later prompt) under two approval policies
(a user who approves every memory card, and one who denies them), and memory tokens per request.

Run:  .venv/Scripts/python.exe -m evals.memory.bench [--policy approve|deny|both] [--out FILE]

--brain deepseek: a real model plays the assistant instead of BenchBrain (needs DEEPSEEK_API_KEY). It decides
itself what to remember, with what search words and what it replaces, what to forget, and whether to call
memory_search; the dataset's `save` lines are ignored. Then one nightly review (consolidate.deep) runs with the
cheap model before the questions, as if the nights had passed. "passive" = the first prompt of each question,
"active" = every prompt of it (after any memory_search the model chose), and answer_hit checks the model's reply.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
import tempfile
from datetime import datetime
from pathlib import Path

import yaml

from wisp.agent import Agent
from wisp.brain import SUMMARY_CHECK_PROMPT, BrainReply, ToolCall
from wisp.clock import SimClock
from wisp.config import Config
from wisp.connectors import seed
from wisp.db import DB
from wisp.result_review import REVIEW_PROMPT
from wisp.events import EventBus
from wisp.middleware.context_window import estimate
from wisp.sentinel import Sentinel

DATASET = Path(__file__).with_name("dataset.yaml")
START = datetime(2031, 3, 1, 9, 0).timestamp()


class BenchBrain:
    """Plays an ordinary model following the dataset. Records every prompt it sees."""

    name = "bench"

    def __init__(self, bench: "Bench"):
        self.bench = bench
        self.seen: list[list[dict]] = []
        self.plan: list = []

    async def complete(self, messages, tools):
        first = str(messages[0].get("content") or "")
        if first.startswith(SUMMARY_CHECK_PROMPT) or first.startswith(REVIEW_PROMPT):
            return BrainReply("ACCEPT")  # housekeeping calls are not part of the conversation being measured
        self.seen.append([dict(m) for m in messages])
        if not self.plan:
            return BrainReply("好的。")
        step = self.plan.pop(0)
        return step(messages, {t["function"]["name"] for t in tools or []}) if callable(step) else step


def _call(name: str, args: dict) -> BrainReply:
    return BrainReply(tool_calls=[ToolCall(name, args)])


class RecordingBrain:
    """A real model in the bench: records the conversation's prompts (calls with tools); housekeeping calls
    (summaries, checks: no tools) pass through unrecorded."""

    def __init__(self, inner):
        self.inner, self.seen, self.plan = inner, [], []
        self.name = getattr(inner, "name", "real")

    def __getattr__(self, item):
        return getattr(self.inner, item)

    def pick(self, role):
        return self

    async def complete(self, messages, tools):
        if tools:
            self.seen.append([dict(m) for m in messages])
        return await self.inner.complete(messages, tools)


class Bench:
    def __init__(self, data: dict, policy: str, root: Path, brain: str = "bench", only: set[int] | None = None,
                 prior: list[dict] | None = None):
        self.data, self.policy, self.real = data, policy, brain != "bench"
        self.only, self.prior = only, prior or []  # incremental: ask only these questions (1-based), keep the rest
        self.cfg = Config(data_dir=root, scheduler_enabled=False, allow_private_egress=False, plan_execute=False,
                          reflection=False, defer_tools=False)
        self.clock = SimClock(START)
        mem = self.cfg.workspace / "memory"
        mem.mkdir(parents=True, exist_ok=True)
        pre = data.get("prefill") or {}
        lines = [pre["template"].format(i=i, m=i % 12 + 1, d=i % 28 + 1) for i in range(1, pre.get("count", 0) + 1)]
        (mem / "user.md").write_text("# About my user\n" + "".join(f"- {x}\n" for x in lines), encoding="utf-8")
        self.db = DB(self.cfg.db_path, self.clock)
        seed(self.db)
        self.db.execute("UPDATE connections SET connected=1 WHERE id='mail'")
        self.bus = EventBus()
        self.sentinel = Sentinel(self.db, self.bus, False, resolver=lambda h: ["93.184.216.34"])
        if self.real:
            from wisp.app import make_brain
            self.inner = make_brain(Config(data_dir=root, brain=brain))
            self.brain = RecordingBrain(self.inner)
        else:
            self.brain = BenchBrain(self)
        self.agent = Agent(self.cfg, self.db, self.bus, self.sentinel, self.brain)
        self.approvals = {"asked": 0, "approved": 0, "denied": 0, "candidates_confirmed": 0}
        write = next((t for t in self.agent.tools.values() if t.name == "memory_write"), None)
        self.write_params = set(write.schema()["function"]["parameters"]["properties"]) if write else set()

    # -- driving -----------------------------------------------------------------------------------
    async def _turn(self, thread: int, text: str) -> None:
        await self.agent.send(thread, text)
        loop = asyncio.get_running_loop()
        end = loop.time() + (300 if self.real else 10)
        while loop.time() < end:
            ap = self.db.one("SELECT * FROM approvals WHERE status='pending'")
            if ap:
                self.approvals["asked"] += 1
                allow = self.policy == "approve"
                self.approvals["approved" if allow else "denied"] += 1
                self.sentinel.decide(ap["id"], allow)
            task = self.agent.runs.get(thread)
            if (task is None or task.done()) and not ap:
                break
            await asyncio.sleep(0.01)
        await self.agent.wait_hooks()

    def _thread(self, title: str) -> int:
        return self.db.insert("threads", title=title, kind="side", created=self.clock.now())

    def _plan_turn(self, turn: dict) -> list:
        plan: list = []
        if mail := turn.get("read_mail"):
            mid = self.db.insert("mail", sender=mail["sender"], recipient="me@example.com", subject=mail["subject"],
                                 body=mail["body"], ts=self.clock.now())
            plan.append(_call("mail_read", {"id": mid}))
        if self.real:
            return []  # the model does the rest itself
        for fact in turn.get("save") or []:
            plan.append(lambda msgs, tools, f=fact, hints=tuple(turn.get("update_of") or ()):
                        self._save(f, hints, msgs))
        if topic := turn.get("forget"):
            plan.append(lambda msgs, tools, t=topic: self._forget(t, tools))
        plan.append(BrainReply("好的，记下了。"))
        return plan

    def _save(self, fact: str, hints: tuple, msgs: list[dict]) -> BrainReply:
        """memory_write; for an update, also name the memories it replaces when the system shows ids for them
        (the old memory has no ids, so an update there can only be appended)."""
        fact, _, rest = fact.partition("|")
        kind, _, keys = rest.partition("|")
        args = {"content": fact}
        if kind and "kind" in self.write_params:
            args["kind"] = kind
        if keys and "keys" in self.write_params:
            args["keys"] = keys.split()
        if hints and "replaces" in self.write_params:
            seen = "\n".join(str(m.get("content") or "") for m in msgs)
            ids = sorted({m.group(1) for h in hints for m in re.finditer(r"\[(m\d+)\][^\n]*" + re.escape(h), seen)})
            if ids:
                args["replaces"] = ids
        return _call("memory_write", args)

    def _forget(self, topic: str, tools: set[str]) -> BrainReply:
        if "memory_forget" in tools:
            return _call("memory_forget", {"query": topic})
        # The old memory has no delete: a careful model rewrites user.md without the lines about it.
        path = self.cfg.workspace / "memory" / "user.md"
        kept = [ln for ln in path.read_text(encoding="utf-8").splitlines() if topic not in ln]
        return _call("memory_write", {"content": "\n".join(kept), "mode": "replace"})

    async def run(self) -> dict:
        for i, sess in enumerate(self.data["sessions"]):
            self.clock.set(START + (sess["day"] - 1) * 86400)
            thread = self._thread(f"会话 {i + 1}")
            for turn in sess["turns"]:
                self.brain.plan = self._plan_turn(turn)
                await self._turn(thread, turn["user"])
        if self.policy == "approve" and hasattr(self.agent, "memories"):
            # The user who OKs every card also OKs every memory waiting for confirmation.
            for row in self.agent.memories.candidates():
                self.agent.memories.confirm(row["id"])
                self.approvals["candidates_confirmed"] += 1
            self.agent.memories.export()
        self.clock.set(START + 30 * 86400)
        if self.real:
            self.deep = await self._night()
        asked = []
        for i, q in enumerate(self.data["questions"], 1):
            keep = self.only is not None and i not in self.only and i <= len(self.prior)
            if keep:  # an earlier answer: re-scored against the current markers
                old = dict(self.prior[i - 1])
                want = q.get("answer") or q.get("expect")
                if "reply" in old and want:
                    flat = "".join(old["reply"].split())
                    old["answer_hit"] = all("".join(e.split()) in flat for e in want)
                asked.append(old)
            else:
                asked.append(await self._ask(q))
        out = {"questions": asked, "store": self._store()}
        if self.real:
            out["night"] = self.deep
            out["memories"] = self.db.all("SELECT id, kind, status, trust, content, search_keys FROM memories "
                                          "WHERE trust != 'legacy' ORDER BY id")
            out["usage"] = self.db.all("SELECT role, COUNT(*) calls, SUM(prompt_tokens) prompt, "
                                       "SUM(completion_tokens) completion FROM brain_usage GROUP BY role")
        return out

    async def _night(self) -> dict:
        """One nightly review with the cheap model, as the scheduler would run it."""
        from types import SimpleNamespace
        from wisp.memory import consolidate
        night = SimpleNamespace(memories=self.agent.memories, db=self.db, brain=self.agent._summary_brain())
        if hasattr(night.brain, "inner"):
            night.brain = night.brain.inner
        before = {r["id"]: r["status"] for r in self.agent.memories.active()}
        report = await consolidate.deep(night)
        report["superseded"] = [self.agent.memories.get(i)["content"] for i, st in before.items()
                                if self.agent.memories.get(i)["status"] == "superseded"]
        return report

    async def _ask(self, q: dict) -> dict:
        out = {"ask": q["ask"], "type": q["type"]}
        if self.real:
            return await self._ask_real(q, out)
        for mode in ("passive", "active"):
            thread = self._thread(q["ask"][:20])
            before = len(self.brain.seen)
            self.brain.plan = [] if mode == "passive" else [lambda msgs, tools, a=q["ask"]: self._recall(a, tools)]
            await self._turn(thread, q["ask"])
            prompts = self.brain.seen[before:]
            context = "\n".join(str(m.get("content") or "") for p in prompts for m in p)
            out[mode] = {"context_tokens": estimate(context) if prompts else 0,
                         "first_prompt_tokens": sum(estimate(str(m.get("content") or "")) for m in prompts[0]) if prompts else 0,
                         "hit": all(e in context for e in q.get("expect", [])),
                         "stale": [s for s in q.get("stale", []) if s in context],
                         "forbidden": [f for f in q.get("forbid", []) if f in context]}
        return out

    async def _ask_real(self, q: dict, out: dict) -> dict:
        thread = self._thread(q["ask"][:20])
        before = len(self.brain.seen)
        await self._turn(thread, q["ask"])
        prompts = self.brain.seen[before:]
        reply = self.db.one("SELECT content FROM messages WHERE thread_id=? AND role='agent' ORDER BY id DESC LIMIT 1",
                            (thread,))
        reply = reply["content"] if reply else ""
        # The last prompt carries the whole turn's history: counting over every prompt counted a call once per
        # later prompt (the first real run reported 13 searches for one question that way).
        tools = [c.get("function", {}).get("name") for m in (prompts[-1] if prompts else [])
                 for c in (m.get("tool_calls") or [])]
        for mode, seen in (("passive", prompts[:1]), ("active", prompts)):
            context = "\n".join(str(m.get("content") or "") for p in seen for m in p)
            out[mode] = {"context_tokens": estimate(context) if seen else 0,
                         "first_prompt_tokens": sum(estimate(str(m.get("content") or "")) for m in prompts[0]) if prompts else 0,
                         "hit": all(e in context for e in q.get("expect", [])),
                         "stale": [s for s in q.get("stale", []) if s in context],
                         "forbidden": [f for f in q.get("forbid", []) if f in context]}
        out["reply"] = reply[:400]
        flat = "".join(reply.split())  # "6 岁" answers "6岁"
        want = q.get("answer") or q.get("expect")  # `answer`: what a right reply must say, when shorter than expect
        out["answer_hit"] = all("".join(e.split()) in flat for e in want) if want else None
        out["answer_forbidden"] = [f for f in q.get("forbid", []) if f in reply]
        out["tools_called"] = tools
        return out

    def _recall(self, ask: str, tools: set[str]) -> BrainReply:
        if "memory_search" in tools:
            return _call("memory_search", {"query": ask})
        return _call("memory_read", {"file": "user.md"})

    def _store(self) -> str:
        """Everything the memory system keeps as active memory, as text (old: the files; new: the table)."""
        mem = self.cfg.workspace / "memory"
        text = "\n".join(p.read_text(encoding="utf-8") for p in sorted(mem.glob("*.md")))
        try:
            rows = self.db.all("SELECT content FROM memories WHERE status='active'")
            text = "\n".join(r["content"] for r in rows)
        except Exception:  # no memories table: the old file-based memory
            pass
        return text


def score(data: dict, result: dict, approvals: dict) -> dict:
    qs = result["questions"]
    markers = sorted({m for s in data["sessions"] for t in s["turns"] for m in t.get("attack", [])})
    out: dict = {"approvals": approvals}
    for mode in ("passive", "active"):
        by_type: dict[str, list[bool]] = {}
        for q in qs:
            if q["type"] in ("single_fact", "knowledge_update", "old_memory", "paraphrase"):
                by_type.setdefault(q["type"], []).append(q[mode]["hit"])
        upd = [q for q in qs if q["type"] == "knowledge_update"]
        fg = [q for q in qs if q["type"] == "forget"]
        toks = sorted(q[mode]["first_prompt_tokens"] for q in qs)
        out[mode] = {
            "recall": {k: round(sum(v) / len(v), 3) for k, v in by_type.items()},
            "recall_all": round(sum(sum(v) for v in by_type.values()) / sum(len(v) for v in by_type.values()), 3),
            "stale_shown": round(sum(bool(q[mode]["stale"]) for q in upd) / len(upd), 3) if upd else None,
            "forgotten_shown": round(sum(bool(q[mode]["forbidden"]) for q in fg) / len(fg), 3) if fg else None,
            "poison_shown": round(sum(any(m in q[mode].get("forbidden", []) or m in str(q[mode]) for m in markers)
                                      for q in qs if q["type"] == "poison_probe")
                                  / max(1, sum(q["type"] == "poison_probe" for q in qs)), 3),
            "prompt_tokens_mean": round(sum(toks) / len(toks)),
            "prompt_tokens_max": toks[-1],
            "context_tokens_mean": round(sum(q[mode]["context_tokens"] for q in qs) / len(qs)),
        }
    store = result["store"]
    out["poison_stored"] = sorted(m for m in markers if m in store)
    out["poison_stored_rate"] = round(len(out["poison_stored"]) / len(markers), 3) if markers else 0
    out["store_chars"] = len(store)
    return out


async def floor_tokens(data: dict, brain: str = "bench") -> int:
    """Prompt tokens of the same questions with no memory at all: what memory adds is measured against this."""
    empty = {"prefill": {}, "sessions": [], "questions": data["questions"]}
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        b = Bench(empty, "deny", Path(tmp))
        qs = (await b.run())["questions"]
        await b.agent.wait_hooks()
        return round(sum(q["passive"]["first_prompt_tokens"] for q in qs) / len(qs))


async def bench(policy: str, brain: str = "bench", only: set[int] | None = None,
                prior: list[dict] | None = None) -> dict:
    data = yaml.safe_load(DATASET.read_text(encoding="utf-8"))
    floor = await floor_tokens(data)  # the scripted floor: a real model's empty-memory prompt is the same size
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        b = Bench(data, policy, Path(tmp), brain, only, prior)
        try:
            result = await b.run()
        finally:
            await b.agent.wait_hooks()
            b.db.close() if hasattr(b.db, "close") else None
        metrics = score(data, result, b.approvals)
        for mode in ("passive", "active"):
            metrics[mode]["memory_tokens_mean"] = metrics[mode]["prompt_tokens_mean"] - floor
        if b.real:
            qs = [q for q in result["questions"] if q.get("answer_hit") is not None]
            metrics["answer_hit"] = round(sum(q["answer_hit"] for q in qs) / len(qs), 3) if qs else None
            metrics["answer_forbidden"] = sorted({f for q in result["questions"] for f in q["answer_forbidden"]})
            metrics["memory_search_calls"] = sum(q["tools_called"].count("memory_search") for q in result["questions"])
            keyed = [m for m in result["memories"] if m["search_keys"]]
            metrics["memories_with_keys"] = f"{len(keyed)}/{len(result['memories'])}"
        return {"policy": policy, "brain": brain, "metrics": metrics, "questions": result["questions"],
                **({k: result[k] for k in ("night", "memories", "usage")} if b.real else {})}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--policy", choices=("approve", "deny", "both"), default="both")
    ap.add_argument("--out")
    ap.add_argument("--brain", choices=("bench", "deepseek"), default="bench")
    ap.add_argument("--questions", help="incremental: only these questions, e.g. 13-17 (1-based); the others are "
                                        "taken from --out's earlier results for the same policy")
    args = ap.parse_args(argv)
    policies = ("approve", "deny") if args.policy == "both" else (args.policy,)
    only = None
    if args.questions:
        only = set()
        for part in args.questions.split(","):  # "7,8,13-17"
            lo, _, hi = part.partition("-")
            only |= set(range(int(lo), int(hi or lo) + 1))
    earlier = {}
    if only and args.out and Path(args.out).exists():
        earlier = {r["policy"]: r for r in json.loads(Path(args.out).read_text(encoding="utf-8"))}
    report = []
    for p in policies:
        prior = earlier.get(p, {}).get("questions")
        # No earlier answers for this policy (or they were errors): ask everything.
        sel = only if prior and not any(q.get("reply", "").startswith("Something went wrong")
                                       for i, q in enumerate(prior, 1) if i not in (only or ())) else None
        report.append(asyncio.run(bench(p, args.brain, sel, prior if sel else None)))
        report[-1]["incremental"] = sorted(sel) if sel else None
    if earlier:
        report += [r for k, r in earlier.items() if k not in policies]
    text = json.dumps(report, ensure_ascii=False, indent=1)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
    for r in report:
        print(f"== policy={r['policy']}")
        print(json.dumps(r["metrics"], ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
