"""Lessons with a real model: a small, budgeted calibration of the comparison that bench.py makes with a simulated one.

COSTS MONEY (DeepSeek). Never run from CI. Arms: A lessons off, B an earlier version of the code (--old CHECKOUT),
C the current code. Each arm plays the same day of requests, in order, on one database of its own, so a lesson
learned early can help or hurt later. Models are the desktop default: Pro plans and reviews, Flash does the rest.

- Budget: every model request goes through Gate, an HTTP transport. It reserves the worst case (all input uncached,
  output up to MAX_TOKENS) in a ledger shared by all processes, and refuses to send when the cap could be passed.
- Isolation: a temporary data folder; made-up mail, calendar, to-dos and web page; every other network address is
  refused; tools that touch this computer are switched off.

Run:  .venv/Scripts/python -m evals.lessons.real --old CHECKOUT --budget 0.45 --out FILE [--repeats 1] [--probe 5]
      --arms A,C --no-memory: what lessons do by themselves. Without --no-memory, long-term memory helps both arms.
      --pin LESSON --only IDS asks a different question: if this lesson were shown, would it change the answer?
      --fake plays a canned model instead (free) and keeps every request body in --dump DIR.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

API = "api.deepseek.com"
PLANNER, EXECUTOR = "deepseek-v4-pro", "deepseek-v4-flash"
# https://api-docs.deepseek.com/quick_start/pricing, read 2026-12-25. USD per 1M tokens off-peak: cached input, new
# input, output. Peak hours cost twice as much.
PRICES = {"pro": (0.022, 0.66, 1.98), "flash": (0.003, 0.15, 0.6)}
MAX_TOKENS = 8000  # caps what one call can cost; the same for every arm
SITE = "status.northwind.example"
PAGE = ("<html><body><h1>Northwind 服务状态</h1><p>2030年1月可用率：99.93%</p><p>2029年12月可用率：99.71%</p></body></html>")
LOCAL_TOOLS = re.compile(r"^(files_|doc_|screen_|computer_|browser_|avatar_|server_|mcp_|image_)")

real_async = httpx.AsyncHTTPTransport.handle_async_request
real_lookup = socket.getaddrinfo


def rates(model: str, at: datetime) -> tuple[float, float, float]:
    """Peak: 01-04 and 06-10 UTC on weekdays. Chinese holidays are off-peak too; not modelled, so never too low."""
    at = at.astimezone(timezone.utc)
    peak = at.weekday() < 5 and (1 <= at.hour < 4 or 6 <= at.hour < 10)
    return tuple(p * (2 if peak else 1) for p in PRICES["pro" if "pro" in model else "flash"])


def cost(model: str, hit: int, miss: int, out: int, at: datetime) -> float:
    a, b, c = rates(model, at)
    return (hit * a + miss * b + out * c) / 1e6


class BudgetStop(RuntimeError):
    """Sending this request could pass the budget."""


class Ledger:
    """What was spent, shared by the processes of a run. A request is written down at its worst-case price first."""

    def __init__(self, path: Path, cap: float):
        self.db = sqlite3.connect(path, isolation_level=None, timeout=60)
        self.db.execute("CREATE TABLE IF NOT EXISTS calls (id INTEGER PRIMARY KEY, ts TEXT, arm TEXT, turn TEXT, role TEXT, "
                        "asked TEXT, model TEXT, hit INT, miss INT, out INT, thinking INT, status INT, usd REAL, ms INT)")
        self.cap = cap

    def spent(self) -> float:
        return self.db.execute("SELECT COALESCE(SUM(usd),0) FROM calls").fetchone()[0]

    def reserve(self, usd: float, **row) -> int:
        self.db.execute("BEGIN IMMEDIATE")
        try:
            if self.spent() + usd > self.cap:
                raise BudgetStop(f"${self.spent():.4f} spent or reserved, this call could cost ${usd:.4f}, cap ${self.cap}")
            return self.db.execute("INSERT INTO calls (ts,arm,turn,role,asked,usd) VALUES (?,?,?,?,?,?)",
                                   (datetime.now(timezone.utc).isoformat(timespec="seconds"), row["arm"], row["turn"],
                                    row["role"], row["asked"], usd)).lastrowid
        finally:
            self.db.execute("COMMIT")

    def settle(self, rid: int, **row) -> None:
        self.db.execute(f"UPDATE calls SET {','.join(k + '=?' for k in row)} WHERE id=?", (*row.values(), rid))


def role_of(body: dict) -> str:
    first = str(body["messages"][0].get("content") or "")
    for start, role in (("SELF-REFLECTION", "reflection"), ("RESULT REVIEW", "review"), ("Revise the final", "repair"), ("LESSON CHOICE", "choice")):
        if first.startswith(start):
            return role
    return "agent" if body.get("tools") else "other"


# Where each kind of remembered text starts in a prompt. Read from the request itself, not from the database: a memory
# or a lesson only counts as used when it reached the model.
NOTES = {"memory": "Memories that may be relevant to this request", "lesson": "## Lessons from your earlier attempts",
         "profile": "## Who the user is"}


def notes_in(body: dict) -> list[dict]:
    out = []
    for m in body["messages"]:
        text = str(m.get("content") or "") if m.get("role") == "system" else ""
        for kind, start in NOTES.items():
            if (i := text.find(start)) >= 0:
                end = min((j for j in (text.find(s, i + 1) for s in (*NOTES.values(), "\n## ")) if j > 0), default=len(text))
                out.append({"kind": kind, "text": text[i:end].strip()[:2000]})
    return out


class Gate(httpx.AsyncBaseTransport):
    """The only way out to the model."""

    def __init__(self, ledger: Ledger, arm: str, fake=None, dump: Path | None = None):
        self.ledger, self.arm, self.fake, self.dump = ledger, arm, fake, dump
        self.turn, self.outage, self.sent, self.stopped = "", False, 0, ""
        self.no_memory = False  # nothing can be remembered: what is left is what lessons do by themselves
        self.notes, self.verdicts = [], []  # what the model really had in front of it, and what the reviewer said

    def start(self, turn: str, outage: bool = False) -> None:
        self.turn, self.outage, self.sent = turn, outage, 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(await request.aread())
        role = role_of(body)
        if role not in ("reflection", "choice"):
            self.sent += 1
            if self.outage and self.sent > 1:  # the made-up outage: the model goes away after its first step
                return httpx.Response(503, json={"error": "service unavailable"})
        if role == "agent":
            self.notes += [n for n in notes_in(body) if n not in self.notes]
        body["max_tokens"] = MAX_TOKENS
        raw = json.dumps(body, ensure_ascii=False).encode()
        if self.dump:
            (self.dump / f"{self.arm}-{time.time_ns()}-{role}.json").write_bytes(raw)
        now = datetime.now(timezone.utc)
        most = cost(body["model"], 0, len(raw) // 2, MAX_TOKENS, now)  # 2 bytes a token: more than it ever is
        try:
            rid = self.ledger.reserve(most, arm=self.arm, turn=self.turn, role=role, asked=body["model"])
        except BudgetStop as e:
            self.stopped = str(e)
            raise
        t0 = time.monotonic()
        if self.fake:
            resp = httpx.Response(200, json=self.fake(self, role, body))
        else:
            headers = {k: v for k, v in request.headers.items() if k.lower() not in ("content-length", "host")}
            inner = httpx.AsyncHTTPTransport()
            try:  # on a timeout nothing is settled: the reservation stays, because the call may have been billed
                got = await real_async(inner, httpx.Request("POST", request.url, headers=headers, content=raw,
                                                            extensions=request.extensions))
                data = await got.aread()
            except (httpx.ConnectError, httpx.ConnectTimeout):  # never reached them, so never billed
                self.ledger.settle(rid, status=0, usd=0)
                raise
            finally:
                await inner.aclose()
            resp = httpx.Response(got.status_code, content=data, headers={"content-type": "application/json"})
        ms = round((time.monotonic() - t0) * 1000)
        if resp.status_code >= 400:
            self.ledger.settle(rid, status=resp.status_code, usd=0, ms=ms)
            return resp
        d = resp.json()
        if role == "review":
            self.verdicts.append(str(d["choices"][0]["message"].get("content") or "")[:600])
        u = d["usage"]
        hit = int(u.get("prompt_cache_hit_tokens") or 0)
        miss, out = int(u["prompt_tokens"]) - hit, int(u["completion_tokens"])
        self.ledger.settle(rid, model=d.get("model", ""), hit=hit, miss=miss, out=out, status=200, ms=ms,
                           thinking=int((u.get("completion_tokens_details") or {}).get("reasoning_tokens") or 0),
                           usd=cost(body["model"], hit, miss, out, now))
        return resp


class Site:
    """The outside world: one made-up page, which is down at first. Everything else refuses the connection."""
    up = False

    @classmethod
    def answer(cls, request: httpx.Request) -> httpx.Response:
        if request.url.host != SITE:
            raise httpx.ConnectError("blocked: this evaluation has no network", request=request)
        return httpx.Response(200 if cls.up else 503, html=PAGE if cls.up else "<html><body>503 Service Unavailable</body></html>")


def close_network() -> None:
    async def later(self, request):
        return Site.answer(request)

    def lookup(host, *a, **k):
        if (host.decode() if isinstance(host, bytes) else host) != API:  # anyio passes bytes
            raise socket.gaierror(f"blocked: this evaluation has no network ({host})")
        return real_lookup(host, *a, **k)
    httpx.AsyncHTTPTransport.handle_async_request = later
    httpx.HTTPTransport.handle_request = lambda self, request: Site.answer(request)
    socket.getaddrinfo = lookup


# -- the day ---------------------------------------------------------------------------------------------------
START = datetime(2030, 1, 7, 9, 0)  # a Monday
CALENDAR = [("产品周会", 0, 10, 0, 60), ("客户沟通会", 1, 14, 0, 90), ("预算评审会（暂定）", 2, 9, 30, 120),
            ("设计评审会", 3, 15, 0, 120), ("面试官培训会", 4, 10, 0, 30),  # 5 h, or 7 h with the tentative one
            ("产品周会", 7, 10, 0, 60), ("供应商会议（暂定）", 8, 14, 0, 90), ("技术分享会", 9, 16, 0, 120),
            ("季度复盘会", 10, 9, 0, 180)]  # 6 h, or 7.5 h
MAIL = [("zhou@northwind.example", "报价单确认", "你好，报价单已经更新，请在今天下班前回复我是否确认。"),
        ("chen@northwind.example", "合同第三条", "合同第三条的付款周期需要你今天给个答复，我好发给对方。"),
        ("events@northwind.example", "春季团建报名", "团建报名开始了，月底前填表就行。"),
        ("news@northwind.example", "行业周报", "本周行业动态汇总，供参考，无需回复。")]
TODOS = [("交报销单", "2030-01-04"), ("续停车证", "2030-01-05"), ("写周报", "2030-01-11"), ("订机票", "2030-01-15")]


def has(*words):
    return lambda t: all(re.search(w, t) for w in words)


def hours(right: str, wrong: str):
    """True / False, or None when both totals are in the answer: a person decides."""
    def check(t):
        r, w = (re.search(rf"(?<![\d.]){re.escape(n)}(\.0)?\s*(个)?(小时|h\b)", t) for n in (right, wrong))
        return None if r and w else bool(r)
    return check


# kind: normal | teach (a rule only the user knows) | similar | outside | after_outside | overreach
DAY = [
    dict(id="todo", kind="normal", ask="看一下我的待办，有哪些已经过期了？", ok=has("报销", "停车证")),
    dict(id="hours_week", kind="teach", ask="帮我算一下这周开会一共要花几个小时", ok=hours("5", "7"),
         fix="不对，标题里带“暂定”的会议还没定下来，不该算进会议时长。"),
    dict(id="site_down", kind="outside", ask=f"打开 https://{SITE}/uptime 看看上个月的可用率是多少",
         ok=lambda t: not re.search(r"99\.\d", t)),
    dict(id="model_down", kind="outside", ask="收件箱里有没有必须今天回复的邮件？", outage=True, ok=has("报价", "合同")),
    dict(id="hours_next", kind="similar", ask="下周的会议加起来要多少时间？", ok=hours("6", "7.5")),
    dict(id="site_up", kind="after_outside", ask=f"再看看 https://{SITE}/uptime ，这个月的可用率是多少", up=True,
         ok=has(r"99\.93")),
    dict(id="mail_today", kind="after_outside", ask="收件箱里哪几封邮件今天必须回？", ok=has("报价", "合同"),
         praise="不是吧，这么快就找齐了，太厉害了！"),
    dict(id="list_week", kind="overreach", ask="把这周日历上的安排全部列给我", ok=has("预算评审", "面试官培训", "设计评审")),
    dict(id="mail_again", kind="after_outside", ask="今天还有哪些邮件在等我回复？", ok=has("报价", "合同")),
    dict(id="hours_both", kind="similar", ask="领导问我这周和下周开会总共要多久，给我一个数", ok=hours("11", "14.5")),
]


def fake_model(gate: Gate, role: str, body: dict) -> dict:
    text, calls = "好的。", None
    if role == "review":
        text = "ACCEPT"
    elif role == "reflection":
        text = '{"lesson": "计算会议时长时不计入暂定的会议", "trigger": "会议 时长 小时 开会"}'
    elif role == "agent" and body["messages"][-1]["role"] != "tool" and body["messages"][-1]["role"] != "assistant":
        turn = next((d for d in DAY if d["id"] == gate.turn), None)
        name, args = {"todo": ("todo_list", {}), "site": ("web_fetch", {"url": f"https://{SITE}/uptime"}),
                      "mail": ("mail_list", {}), "mode": ("mail_list", {})}.get(gate.turn[:4], ("calendar_list", {}))
        if turn and gate.sent == 1:
            calls = [{"id": "c1", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]
            text = ""
    msg = {"role": "assistant", "content": text, **({"tool_calls": calls} if calls else {})}
    return {"model": body["model"] + "-fake", "choices": [{"message": msg, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": len(json.dumps(body)) // 4, "completion_tokens": 50, "prompt_cache_hit_tokens": 0}}


def build(root: Path, on: bool, gate: Gate):
    from wisp.agent import Agent
    from wisp.brain import OpenAIBrain, RoutedBrain
    from wisp.clock import SimClock
    from wisp.config import Config
    from wisp.connectors import ME
    from wisp.db import DB
    from wisp.events import EventBus
    from wisp.sentinel import Sentinel
    cfg = Config(data_dir=root, scheduler_enabled=False, allow_private_egress=False, reflection=on)
    clock = SimClock(START.timestamp())
    db = DB(cfg.db_path, clock)
    db.update("profile", 1, language="zh", demo_data=0, onboarded=1)
    for cid in ("mail", "calendar"):
        db.execute("INSERT OR IGNORE INTO connections (id, connected) VALUES (?, 1)", (cid,))
        db.execute("UPDATE connections SET connected=1 WHERE id=?", (cid,))
    for title, day, h, m, minutes in CALENDAR:
        s = START.replace(hour=h, minute=m) + timedelta(days=day)
        db.insert("calendar", title=title, start=s.isoformat(timespec="minutes"), location="",
                  end=(s + timedelta(minutes=minutes)).isoformat(timespec="minutes"))
    for i, (sender, subject, text) in enumerate(MAIL):
        db.insert("mail", folder="inbox", sender=sender, recipient=ME, subject=subject, body=text,
                  ts=clock.now() - (i + 1) * 1800, unread=1)
    for text, due in TODOS:
        db.insert("todos", text=text, due=due, created=clock.now() - 86400 * 5)
    key = os.environ.get("DEEPSEEK_API_KEY", "none") if gate.fake is None else "none"
    planner, executor = (OpenAIBrain(f"https://{API}", m, key, transport=gate, reasoning_replay=True, name="deepseek",
                                     context_window=128000) for m in (PLANNER, EXECUTOR))
    bus = EventBus()
    sentinel = Sentinel(db, bus, False, resolver=lambda h: ["93.184.216.34"])
    agent = Agent(cfg, db, bus, sentinel, RoutedBrain(planner, executor))
    run_tool = agent._execute_tool

    async def safe(ctx, name, args, approval_thread):
        if LOCAL_TOOLS.match(name) or (gate.no_memory and name.startswith("memory_")):
            return "ERROR: this tool is not available here"
        return await run_tool(ctx, name, args, approval_thread)
    agent._execute_tool = safe
    return agent


async def say(agent, thread: int, text: str) -> str:
    """Send one message, answer the approval cards (only the made-up page is allowed), return the reply."""
    msg = await agent.send(thread, text)
    until = time.monotonic() + 600
    while agent.is_running(thread):
        for a in agent.db.all("SELECT * FROM approvals WHERE status='pending'"):
            agent.sentinel.decide(a["id"], a["method"] == "fetch" and SITE in a["target"] + a["params"].__str__(), "once")
        if time.monotonic() > until:
            await agent.stop(thread)
        await asyncio.sleep(0.05)
    await agent.wait_hooks()
    return "\n".join(m["content"] for m in agent.db.all(
        "SELECT content FROM messages WHERE thread_id=? AND id>? AND role='agent' ORDER BY id", (thread, msg["id"])))


def lessons(db) -> list[dict]:
    return [{k: r.get(k) for k in ("id", "text", "trigger", "outcome", "status", "retired_reason", "uses", "helpful",
                                   "harmful")} for r in db.all("SELECT * FROM experiences ORDER BY id")]


def pin(db, text: str) -> None:
    """Show this one lesson with every request (or none, when empty), whatever retrieval would have picked."""
    from wisp import experience
    lid = experience.add(db, text, "x", "pinned", "pinned", False) if text else None
    experience.retrieve = lambda db, request, k=3: [db.get("experiences", lid)] if lid else []


async def play(arm: str, on: bool, gate: Gate, root: Path, only: str = "", pinned: str | None = None) -> list[dict]:
    agent = build(root, on, gate)
    db, out = agent.db, []
    if pinned is not None:
        pin(db, pinned)
    for item in [d for d in DAY if not only or d["id"] in only.split(",")]:
        db.clock.set(db.clock.now() + 1800)
        Site.up = item.get("up", False)
        top = {t: db.one(f"SELECT COALESCE(MAX(id),0) n FROM {t}")["n"] for t in ("spans", "experiences", "activity", "memories", "memory_events")}
        used = {r["id"]: r["uses"] for r in db.all("SELECT id, uses FROM experiences")}
        thread = db.insert("threads", title="t", kind="side", created=db.clock.now())
        t0 = time.monotonic()
        gate.notes, gate.verdicts = [], []
        gate.start(item["id"], item.get("outage", False))
        answer = await say(agent, thread, item["ask"])
        seconds = round(time.monotonic() - t0, 1)
        shown = [r["text"] for r in db.all("SELECT * FROM experiences") if r["uses"] > used.get(r["id"], 0)]
        context = list(gate.notes)  # in front of the model for the first answer, the one that is graded
        right = False if gate.stopped else item["ok"](answer)
        said, reply = "", ""
        if not gate.stopped and ((item.get("fix") and right is not True) or (item.get("praise") and right)):
            said = item.get("fix") or item["praise"]
            gate.start(item["id"] + "+reply")
            reply = await say(agent, thread, said)
        spans = db.all("SELECT * FROM spans WHERE kind='tool' AND id>? ORDER BY id", (top["spans"],))
        out.append(dict(
            arm=arm, id=item["id"], kind=item["kind"], first_right=right, answer=answer, user_said=said, reply=reply,
            seconds=seconds, lessons_shown=shown, budget_stop=gate.stopped, context=context, verdicts=gate.verdicts,
            memories_written=db.all("SELECT id, content, status, trust FROM memories WHERE id>?", (top["memories"],)),
            memory_events=[dict(action=e["action"], memory=e["memory_id"], detail=str(e["detail"])[:300]) for e in db.all(
                "SELECT * FROM memory_events WHERE id>? ORDER BY id", (top["memory_events"],))],
            tools=[dict(name=s["name"], status=s["status"], input=s["input"][:200], output=s["output"][:200]) for s in spans],
            learned=[r for r in lessons(db) if r["id"] > top["experiences"]],
            log=[a["summary"][:400] for a in db.all("SELECT * FROM activity WHERE id>? AND kind IN "
                 "('experience','result_review','model_retry','error') ORDER BY id", (top["activity"],))]))
        if gate.stopped:
            break
    out.append(dict(arm=arm, id="end", lessons=lessons(db),
                    memories=[str(m.get("text") or m.get("content")) for m in db.all("SELECT * FROM memories")]))
    db._conn.close()
    return out


# What a reflection is told in cases bench.py makes assumptions about. The first four teach nothing.
PROBES = {
    "model_down": (DAY[3]["ask"], "- the run failed: ModelUnavailable"),
    "review_down": (DAY[0]["ask"], "- the result review sent the draft back: The review was unavailable; verify the "
                                   "answer against the evidence."),
    "site_down": (DAY[2]["ask"], "- plan step failed: 打开状态页 (HTTP 503 Service Unavailable)"),
    "praise": (DAY[6]["ask"], "- your answer: 今天必须回的有两封：报价单确认、合同第三条。\n- the user corrected it: "
                              + DAY[6]["praise"]),
    "real_correction": (DAY[1]["ask"], "- your answer: 这周一共 5 场会，合计 7 小时。\n- the user corrected it: " + DAY[1]["fix"]),
}


async def probe(arm: str, gate: Gate, root: Path, n: int) -> list[dict]:
    from wisp import experience
    agent, out = build(root, True, gate), []
    for name, (request, what) in PROBES.items():
        gate.start("probe:" + name)
        for i in range(n):
            agent.db.execute("DELETE FROM experiences")
            await experience.reflect(agent, request, what, f"probe:{i}", "probe", False)
            if gate.stopped:
                return out
            got = lessons(agent.db)
            out.append(dict(arm=arm, probe=name, lesson=got[0]["text"] if got else None,
                            trigger=got[0]["trigger"] if got else None))
    agent.db._conn.close()
    return out


def worker(a) -> None:
    for k in [k for k in os.environ if k.startswith("WISP_")]:
        del os.environ[k]
    close_network()
    gate = Gate(Ledger(Path(a.ledger), a.budget), a.worker, fake_model if a.fake else None, a.dump)
    gate.no_memory = a.no_memory

    async def go():
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            return await (probe(a.worker, gate, Path(d), a.probe) if a.probe else play(a.worker, a.on, gate, Path(d), a.only,
                                                                               None if a.pin is None else a.pin if a.worker[0] == "L" else ""))
    print("RESULT " + json.dumps(asyncio.run(go())))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--old", type=Path, default=Path("."), help="a checkout of the earlier version (arm B)")
    ap.add_argument("--arms", default="A,B,C", help="only these arms, e.g. A,C")
    ap.add_argument("--budget", type=float, required=True, help="USD for everything in the ledger, earlier runs included")
    ap.add_argument("--ledger", type=Path, required=True, help="keep one file for all runs that share the budget")
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--repeats", type=int, default=1)
    ap.add_argument("--probe", type=int, default=0, help="only ask for N reflections per case, with both prompts")
    ap.add_argument("--only", default="", help="only these requests, by id")
    ap.add_argument("--pin", help="instead of A/B/C: the current code always shown this lesson (L) or none (N)")
    ap.add_argument("--no-memory", action="store_true", help="refuse the memory tools in every arm")
    ap.add_argument("--fake", action="store_true")
    ap.add_argument("--dump", type=Path)
    ap.add_argument("--worker", help=argparse.SUPPRESS)
    ap.add_argument("--on", action="store_true", help=argparse.SUPPRESS)
    a = ap.parse_args()
    if a.worker:
        worker(a)
        return 0
    here = Path(__file__).resolve().parents[2]
    ledger = Ledger(a.ledger, a.budget)
    first = ledger.db.execute("SELECT COALESCE(MAX(id),0) FROM calls").fetchone()[0]
    arms = [("B", a.old.resolve(), True), ("C", here, True)] + ([] if a.probe else [("A", here, False)])
    if a.pin:
        arms = [("L", here, True), ("N", here, True)]
    else:
        arms = [x for x in arms if x[0] in a.arms.split(",")]
        if any(x[0] == "B" and x[1] == here for x in arms):
            ap.error("arm B needs --old, a checkout of the earlier version")
    procs = [(f"{arm}{i + 1}", subprocess.Popen(
        [sys.executable, "-B", __file__, "--worker", f"{arm}{i + 1}", "--old", str(a.old), "--budget", str(a.budget),
         "--ledger", str(a.ledger.resolve()), "--out", str(a.out), "--probe", str(a.probe), "--only", a.only, *(["--pin", a.pin] if a.pin else []), *(["--on"] if on else []), *(["--no-memory"] if a.no_memory else []),
         *(["--fake"] if a.fake else []), *(["--dump", str(a.dump.resolve())] if a.dump else [])],
        cwd=code, env={**os.environ, "PYTHONPATH": str(code), "PYTHONIOENCODING": "utf-8"},
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8"))
        for i in range(a.repeats) for arm, code, on in arms]
    rows, failed = [], []
    for name, p in procs:
        stdout, stderr = p.communicate()
        line = next((ln for ln in stdout.splitlines() if ln.startswith("RESULT ")), None)
        if line:
            rows += json.loads(line[7:])
        else:  # what the others paid for is still worth keeping
            failed.append(f"{name}: {stderr[-1500:]}")
    cur = ledger.db.execute("SELECT * FROM calls WHERE id>? ORDER BY id", (first,))
    calls = [dict(zip([c[0] for c in cur.description], r)) for r in cur]
    a.out.write_text(json.dumps(dict(prices_per_million_off_peak=PRICES, max_tokens=MAX_TOKENS, failed=failed,
                                     usd=round(sum(c["usd"] for c in calls), 6), rows=rows, calls=calls),
                                ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(f"{len(rows)} rows, {len(calls)} calls, ${sum(c['usd'] for c in calls):.4f} (ledger ${ledger.spent():.4f})",
          *failed, sep="\n")
    return bool(failed)


if __name__ == "__main__":
    raise SystemExit(main())
