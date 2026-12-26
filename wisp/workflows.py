"""Workflows: the main agent splits a request into a DAG of sub-tasks that run in parallel, survive restarts and can
be cancelled.

Orchestration is LangGraph: each workflow becomes a StateGraph (START -> nodes without dependencies, a join node
waits for ALL its dependencies through add_edge([deps...], node), leaves -> END), compiled with an
AsyncSqliteSaver checkpointer (thread_id "wf-<id>"), so a restart resumes where it stopped and finished nodes are
not run again. A plan review is a LangGraph interrupt() resumed with Command(resume=...) from the user's click.

What Wisp adds around each node (LangGraph has none of this):
- every node is a normal clean-context background run, so Sentinel still gates every tool call inside it;
- taint/untrusted labels flow along the edges: a node whose upstream read outside content starts untrusted and
  gets the upstream results wrapped as untrusted data;
- side effects (write / purchase / computer actions) are recorded under an idempotency key, so a retried node never
  repeats one (agent.execute_tool);
- exclusive resources ("desktop", "file:<path>"): nodes that need the same one never run at the same time, and
  desktop nodes also hold the process-wide desktop lease;
- limits: per-node step cap and timeout, a token budget for the whole workflow, cancellation that stops tool calls
  and expires pending approvals.
"""
from __future__ import annotations

import asyncio
import os
import re
import uuid
from typing import Annotated, Any, TypedDict

# Never send conversations to LangSmith: tracing is forced off before LangGraph is imported.
os.environ["LANGSMITH_TRACING"] = "false"
os.environ["LANGCHAIN_TRACING_V2"] = "false"

from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver  # noqa: E402
from langgraph.graph import END, START, StateGraph  # noqa: E402
from langgraph.types import Command, interrupt  # noqa: E402

from . import computer  # noqa: E402
from .clip import clip  # noqa: E402
from .guard import wrap_untrusted  # noqa: E402
from .lang import say  # noqa: E402

MAX_NODES = 12
CONCURRENCY = 3
NODE_TIMEOUT = 600.0  # seconds per node
DESKTOP_WAIT = 120.0  # how long a desktop node waits for the desktop lease
DEFAULT_BUDGET = 200_000
MAX_BUDGET = 1_000_000
REVIEW_OVER = 6  # workflows with more nodes than this (or any desktop node) wait for the user's go-ahead
FINAL = ("done", "failed", "cancelled")
NODE_FINAL = ("done", "failed", "cancelled", "skipped")
NODE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")
RESOURCE = re.compile(r"^(desktop|file:[^\s]{1,200})$")
WORKFLOW_TOOLS = {"workflow_create", "workflow_status", "workflow_wait", "workflow_result", "workflow_cancel"}


class WorkflowStopped(Exception):
    """Raised inside a node run when its workflow was cancelled or ran out of budget."""


def _merge(a: dict | None, b: dict | None) -> dict:
    return {**(a or {}), **(b or {})}


class WFState(TypedDict):
    results: Annotated[dict, _merge]  # node id -> final node status (the results themselves live in wf_nodes)


def validate(nodes: Any) -> tuple[list[dict], str | None]:
    """Clean the planner's node list, or say what is wrong with it."""
    if not isinstance(nodes, list) or not nodes:
        return [], "nodes must be a non-empty list"
    if len(nodes) > MAX_NODES:
        return [], f"at most {MAX_NODES} nodes"
    out, ids = [], set()
    for n in nodes:
        if not isinstance(n, dict):
            return [], "every node must be an object with id and task"
        nid, task = n.get("id"), n.get("task")
        if not isinstance(nid, str) or not NODE_ID.fullmatch(nid) or nid == "results":
            return [], f"bad node id {nid!r} (letters, digits, - and _, up to 32)"
        if nid in ids:
            return [], f"duplicate node id {nid!r}"
        if not isinstance(task, str) or not task.strip():
            return [], f"node {nid!r} needs a task"
        deps = n.get("depends_on") or []
        res = n.get("resources") or []
        if not isinstance(deps, list) or not all(isinstance(d, str) for d in deps):
            return [], f"depends_on of {nid!r} must be a list of node ids"
        if not isinstance(res, list) or not all(isinstance(r, str) and RESOURCE.fullmatch(r) for r in res):
            return [], f"resources of {nid!r} must be a list of 'desktop' or 'file:<path>'"
        ids.add(nid)
        out.append({"id": nid, "task": task.strip()[:4000], "depends_on": list(dict.fromkeys(deps)),
                    "resources": sorted(set(res))})
    for n in out:
        for d in n["depends_on"]:
            if d == n["id"]:
                return [], f"node {d!r} depends on itself"
            if d not in ids:
                return [], f"node {n['id']!r} depends on unknown node {d!r}"
    # Kahn's algorithm: every node must be reachable in a topological order, or there is a cycle.
    indeg = {n["id"]: len(n["depends_on"]) for n in out}
    ready = [i for i, d in indeg.items() if d == 0]
    seen = 0
    while ready:
        cur = ready.pop()
        seen += 1
        for n in out:
            if cur in n["depends_on"]:
                indeg[n["id"]] -= 1
                if indeg[n["id"]] == 0:
                    ready.append(n["id"])
    if seen != len(out):
        return [], "the dependencies form a cycle"
    return out, None


class WorkflowEngine:
    def __init__(self, agent):
        self.agent, self.db, self.bus = agent, agent.db, agent.bus
        self.path = agent.cfg.data_dir / "workflows.sqlite"
        self.tasks: dict[int, asyncio.Task] = {}  # workflow id -> the task driving its graph
        self.aborts: dict[int, asyncio.Task] = {}
        self.live: dict[int, dict[str, Any]] = {}  # workflow id -> node id -> RunContext of the running node
        self.waiters: dict[int, int] = {}  # workflow id -> workflow_wait calls in progress
        self.locks: dict[str, asyncio.Lock] = {}  # exclusive resources across all workflows
        self._saver = None
        self._saver_cm = None
        self._saver_lock: asyncio.Lock | None = None

    # -- persistence -------------------------------------------------------------------------------
    async def _checkpointer(self) -> AsyncSqliteSaver:
        if self._saver_lock is None:
            self._saver_lock = asyncio.Lock()
        async with self._saver_lock:
            if self._saver is None:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                self._saver_cm = AsyncSqliteSaver.from_conn_string(str(self.path))
                self._saver = await self._saver_cm.__aenter__()
            return self._saver

    async def close(self) -> None:
        # Budget aborts must finish before closing the shared saver/database.
        for t in list(self.aborts.values()):
            await t
        for t in list(self.tasks.values()):
            t.cancel()  # status stays 'running': the next start resumes from the checkpoint
        for t in list(self.tasks.values()):
            try:
                await t
            except BaseException:
                pass
        if self._saver_cm is not None:
            cm, self._saver_cm, self._saver = self._saver_cm, None, None
            await cm.__aexit__(None, None, None)

    # -- rows --------------------------------------------------------------------------------------
    def get(self, wid: int) -> dict | None:
        return self.db.get("workflows", wid)

    def nodes(self, wid: int) -> list[dict]:
        return self.db.all("SELECT * FROM wf_nodes WHERE workflow_id=? ORDER BY id", (wid,))

    def node(self, wid: int, nid: str) -> dict | None:
        return self.db.one("SELECT * FROM wf_nodes WHERE workflow_id=? AND node_id=?", (wid, nid))

    def _set_node(self, wid: int, nid: str, **v) -> None:
        sets = ", ".join(f"{k}=?" for k in v)
        self.db.execute(f"UPDATE wf_nodes SET {sets} WHERE workflow_id=? AND node_id=?", (*v.values(), wid, nid))
        self.bus.publish("workflows", id=wid)

    def _set(self, wid: int, **v) -> None:
        self.db.update("workflows", wid, **v)
        self.bus.publish("workflows", id=wid)

    def leaves(self, wid: int) -> list[dict]:
        nodes = self.nodes(wid)
        used = {d for n in nodes for d in n["depends_on"]}
        return [n for n in nodes if n["node_id"] not in used]

    # -- create / drive ----------------------------------------------------------------------------
    def create(self, title: str, nodes: list[dict], budget_tokens: int | None = None, thread_id: int | None = None,
               tainted: bool = False, untrusted: bool = False, request: str | None = None) -> int:
        clean, err = validate(nodes)
        if err:
            raise ValueError(err)
        budget = max(1000, min(int(budget_tokens or DEFAULT_BUDGET), MAX_BUDGET))
        review = len(clean) > REVIEW_OVER or any("desktop" in n["resources"] for n in clean)
        wid = self.db.insert("workflows", title=str(title).strip()[:120] or "Workflow", status="running",
                             thread_id=thread_id, created=self.db.clock.now(), budget_tokens=budget,
                             review=int(review), untrusted=int(bool(untrusted)), tainted=int(bool(tainted)))
        self.db.update('workflows', wid, request=request or title + '\n' + '\n'.join(n['task'] for n in clean))
        for n in clean:
            self.db.insert("wf_nodes", workflow_id=wid, node_id=n["id"], task=n["task"], depends_on=n["depends_on"],
                           resources=n["resources"], status="pending")
        self.db.log("workflow", f"Workflow #{wid} started: {title} ({len(clean)} steps)", None, workflow_id=wid)
        self._start(wid, {"results": {}})
        return wid

    def _start(self, wid: int, inp: Any) -> None:
        old = self.tasks.get(wid)
        if old and not old.done():
            return
        task = asyncio.create_task(self._drive(wid, inp))
        self.tasks[wid] = task
        task.add_done_callback(lambda t: self.tasks.pop(wid, None) if self.tasks.get(wid) is t else None)

    def _graph(self, wid: int):
        wf = self.get(wid)
        nodes = self.nodes(wid)
        g = StateGraph(WFState)
        entry = START
        if wf["review"]:
            async def review(state: WFState) -> dict:
                interrupt({"workflow": wid})  # resumed only by the user's click (POST /api/workflows/{id}/resume)
                return {}
            g.add_node("_review", review)
            g.add_edge(START, "_review")
            entry = "_review"
        for n in nodes:
            g.add_node(n["node_id"], self._node_fn(wid, n["node_id"]))
        used = set()
        for n in nodes:
            deps = n["depends_on"]
            used.update(deps)
            if not deps:
                g.add_edge(entry, n["node_id"])
            else:
                g.add_edge(deps if len(deps) > 1 else deps[0], n["node_id"])  # a join waits for all of them
        for n in nodes:
            if n["node_id"] not in used:
                g.add_edge(n["node_id"], END)
        return g

    def _config(self, wid: int) -> dict:
        return {"configurable": {"thread_id": f"wf-{wid}"}, "max_concurrency": CONCURRENCY, "recursion_limit": 100}

    async def _drive(self, wid: int, inp: Any) -> None:
        try:
            saver = await self._checkpointer()
            app = self._graph(wid).compile(checkpointer=saver)
            cfg = self._config(wid)
            if inp is None:  # resuming after a restart: continue from the checkpoint, or start if there is none
                st = await app.aget_state(cfg)
                if not st.next and not st.values:
                    inp = {"results": {}}
            if (self.get(wid) or {}).get("status") in FINAL:
                return
            self._set(wid, status="running")
            out = await app.ainvoke(inp, cfg)
            if isinstance(out, dict) and out.get("__interrupt__"):
                self._ask_review(wid)
                return
            await self._finished(wid)
        except asyncio.CancelledError:
            raise  # cancel()/budget already wrote the status; a shutdown leaves 'running' to resume later
        except Exception as e:  # noqa: BLE001 - a broken graph must end as a failed workflow, never hang
            self._close_nodes(wid, "cancelled", "the workflow stopped")
            self._set(wid, status="failed", error=f"engine error: {e}"[:500], finished=self.db.clock.now())
            await self._deliver(wid)

    def _ask_review(self, wid: int) -> None:
        wf = self.get(wid)
        self._set(wid, status="waiting")
        if self.db.one("SELECT id FROM messages WHERE kind='workflow_plan' AND "
                       "json_extract(meta, '$.workflow_id')=?", (wid,)):
            return  # card already shown (e.g. re-driven after a restart)
        self.db.update("workflows", wid, review=2)
        lines = [f"{n['node_id']}: {n['task'][:200]}"
                 + (f"  ({say(self.db, 'After', '依赖')}: {', '.join(n['depends_on'])})" if n["depends_on"] else "")
                 + (f"  [{say(self.db, 'Uses your mouse and keyboard', '使用鼠标键盘')}]"
                    if "desktop" in n["resources"] else "")
                 for n in self.nodes(wid)]
        thread = wf["thread_id"] or self.db.main_thread_id
        # The plan was written by the model; after outside content it carries that label.
        self.agent.post_message(thread, "agent", "workflow_plan", f"{wf['title']}\n" + "\n".join(lines),
                                {"workflow_id": wid}, untrusted=bool(wf["untrusted"]))

    async def resume(self, wid: int, approve: bool) -> dict:
        """The user's answer to the plan review. Only the API calls this (no tool can)."""
        wf = self.get(wid)
        if not wf:
            raise KeyError(wid)
        if wf["status"] != "waiting":
            return wf
        if not approve:
            await self.cancel(wid, say(self.db, "you didn't approve the plan", "你没有批准这个计划"))
            return self.get(wid)
        self._set(wid, status="running")
        self._start(wid, Command(resume=True))
        return self.get(wid)

    async def resume_all(self) -> None:
        """At startup: continue workflows a restart cut off. Finished nodes are not run again (checkpoint + the
        node's own status); a node that was running starts over (its side effects are deduplicated)."""
        for wf in self.db.all("SELECT * FROM workflows WHERE status IN ('running','waiting')"):
            # Node usage is durable after every model response, including an attempt cut off by a crash.
            self._set(wf["id"], tokens_used=sum(n["tokens"] for n in self.nodes(wf["id"])) + wf['review_tokens'])
            self.db.execute("UPDATE wf_nodes SET status='pending' WHERE workflow_id=? AND status='running'",
                            (wf["id"],))
            self.db.log("workflow", f"Resuming workflow #{wf['id']} after a restart", None, workflow_id=wf["id"])
            self._start(wf["id"], None)

    # -- nodes -------------------------------------------------------------------------------------
    def _node_fn(self, wid: int, nid: str):
        async def run(state: WFState) -> dict:
            return {"results": {nid: await self._run_node(wid, nid)}}
        run.__name__ = f"node_{nid}"
        return run

    def _lock(self, name: str) -> asyncio.Lock:
        return self.locks.setdefault(name, asyncio.Lock())

    def used_tokens(self, wid: int) -> int:
        wf = self.get(wid) or {}
        return int(wf.get("tokens_used") or 0) + sum(
            c.tokens - c.workflow_accounted_tokens for c in self.live.get(wid, {}).values())

    def _account(self, wid: int, nid: str, ctx) -> None:
        if ctx is None:
            return
        delta = ctx.tokens - ctx.workflow_accounted_tokens
        if delta:
            if nid == '_review':
                self.db.execute('UPDATE workflows SET review_tokens=review_tokens+? WHERE id=?', (delta, wid))
            else:
                self.db.execute("UPDATE wf_nodes SET tokens=tokens+? WHERE workflow_id=? AND node_id=?", (delta, wid, nid))
            self.db.execute("UPDATE workflows SET tokens_used=tokens_used+? WHERE id=?", (delta, wid))
            ctx.workflow_accounted_tokens = ctx.tokens

    def stop_reason(self, wid: int) -> str | None:
        wf = self.get(wid)
        if not wf or wf["status"] in FINAL:
            return "the workflow was stopped"
        if self.used_tokens(wid) >= wf["budget_tokens"]:
            return "the workflow used up its token budget"
        return None

    def _heartbeat(self, wid: int, nid: str) -> str | None:
        self._account(wid, nid, self.live.get(wid, {}).get(nid))
        self.db.execute("UPDATE wf_nodes SET heartbeat=? WHERE workflow_id=? AND node_id=?",
                        (self.db.clock.now(), wid, nid))
        why = self.stop_reason(wid)
        if why and (self.get(wid) or {}).get("status") not in FINAL and wid not in self.aborts:
            # Over budget: stop the whole workflow (other nodes, pending approvals) from outside this node.
            task = asyncio.create_task(self._abort(wid, "failed", why))
            self.aborts[wid] = task
            task.add_done_callback(lambda t: self.aborts.pop(wid, None))
        return why

    async def _run_node(self, wid: int, nid: str) -> str:
        row = self.node(wid, nid)
        wf = self.get(wid)
        if row is None or wf is None:
            return "skipped"
        if row["status"] in NODE_FINAL:
            return row["status"]  # finished before a restart: never run again
        if wf["status"] in FINAL:
            self._set_node(wid, nid, status="cancelled", finished=self.db.clock.now(), error="the workflow stopped")
            return "cancelled"
        deps = [self.node(wid, d) for d in row["depends_on"]]
        bad = [d["node_id"] for d in deps if d["status"] != "done"]
        if bad:
            self._set_node(wid, nid, status="skipped", finished=self.db.clock.now(),
                           error=f"an earlier step did not finish: {', '.join(bad)}")
            return "skipped"
        if why := self.stop_reason(wid):
            self._set_node(wid, nid, status="skipped", finished=self.db.clock.now(), error=why)
            return "skipped"
        # Labels flow along the edges: outside content or private data upstream comes along with its results.
        untrusted = bool(row["untrusted"] or wf["untrusted"]) or any(d["untrusted"] for d in deps)
        tainted = bool(row["tainted"] or wf["tainted"]) or any(d["tainted"] for d in deps)
        parts = [f"You are doing one step of the workflow “{wf['title']}”.", f"Step {nid}: {row['task']}"]
        if deps:
            parts.append("Results of the steps this one builds on:")
            for d in deps:
                body = d["result"] or "(no result)"
                parts.append(f"[{d['node_id']}] {d['task'][:200]}\n"
                             + (wrap_untrusted(f"workflow:{wid}:{d['node_id']}", body) if d["untrusted"] else body))
        parts.append("Do only this step and give its result as your final answer. Do not save files, create artifacts "
                     "or add to-dos unless this step's task explicitly requires them.")
        run_id = f"wf{wid}-{nid}-{uuid.uuid4().hex[:6]}"
        now = self.db.clock.now()
        self._set_node(wid, nid, status="running", started=now, heartbeat=now, run_id=run_id, error="",
                       untrusted=int(untrusted), tainted=int(tainted))
        holder: dict = {}

        def on_ctx(ctx) -> None:
            ctx.workflow = (wid, nid)
            ctx.source = f"{wf['title']} · {nid}"[:120]
            ctx.stop_check = lambda: self._heartbeat(wid, nid)
            holder["ctx"] = ctx
            self.live.setdefault(wid, {})[nid] = ctx

        status, result, error = "failed", "", ""
        held: list[asyncio.Lock] = []
        desktop = False
        try:
            async with asyncio.timeout(NODE_TIMEOUT):
                for r in row["resources"]:  # fixed order, so two nodes can't deadlock
                    lock = self._lock(r)
                    await lock.acquire()
                    held.append(lock)
                if "desktop" in row["resources"]:
                    if not await computer.acquire_desktop(run_id, f"workflow “{wf['title']}”", wait=DESKTOP_WAIT):
                        raise RuntimeError(f"the desktop is busy ({computer.desktop_holder() or 'another run'})")
                    desktop = True
                final, _ctx = await self.agent.background(
                    "\n\n".join(parts), tainted=tainted, untrusted=untrusted, run_id=run_id, on_ctx=on_ctx)
                status, result = "done", (final or "").strip() or "(no result)"
        except asyncio.TimeoutError:
            error = f"took longer than {int(NODE_TIMEOUT // 60)} minutes"
        except WorkflowStopped as e:
            status, error = "cancelled", str(e)
        except asyncio.CancelledError:
            if (self.get(wid) or {}).get("status") in FINAL:  # cancelled / over budget: this step is over
                self._settle(wid, nid, holder, "cancelled", "", "the workflow stopped")
            else:  # Wisp is closing: the step runs again after the restart (its side effects are deduplicated)
                ctx = holder.get("ctx")
                self._account(wid, nid, ctx)
                self.live.get(wid, {}).pop(nid, None)
                current = self.node(wid, nid)
                self._set_node(wid, nid, status="pending", run_id="",
                               untrusted=int(bool(current["untrusted"] or (ctx and ctx.untrusted_seen))),
                               tainted=int(bool(current["tainted"] or (ctx and ctx.tainted))))
            raise
        except Exception as e:  # noqa: BLE001 - a failing step fails that node, not the engine
            error = str(e)[:500] or type(e).__name__
        finally:
            for lock in held:
                lock.release()
            if desktop:
                computer.release_desktop(run_id)
        self._settle(wid, nid, holder, status, result, error)
        return status

    def _settle(self, wid: int, nid: str, holder: dict, status: str, result: str, error: str) -> None:
        ctx = holder.get("ctx")
        self._account(wid, nid, ctx)
        self.live.get(wid, {}).pop(nid, None)
        row = self.node(wid, nid)
        if row and row["status"] in NODE_FINAL:
            return  # already closed by cancel()
        self._set_node(wid, nid, status=status, told_time=ctx.told_time if ctx else "", result=clip(result, 20000, "The step's answer was longer than a step result may be."), error=error[:500],
                       finished=self.db.clock.now(),
                       untrusted=int(bool(row["untrusted"] or (ctx and ctx.untrusted_seen))),
                       tainted=int(bool(row["tainted"] or (ctx and ctx.tainted))))

    # -- ending ------------------------------------------------------------------------------------
    def _close_nodes(self, wid: int, status: str, error: str) -> None:
        for n in self.nodes(wid):
            if n["status"] not in NODE_FINAL:
                if n["run_id"]:
                    self.agent.sentinel.expire_run(n["run_id"])  # its approval cards go stale
                self._set_node(wid, n["node_id"], status=status, error=error, finished=self.db.clock.now())

    async def _abort(self, wid: int, status: str, reason: str) -> None:
        wf = self.get(wid)
        if not wf or wf["status"] in FINAL:
            return
        self._set(wid, status=status, error=reason[:500], finished=self.db.clock.now())
        # Do this before yielding to graph cancellation: readers of a final workflow must never see pending
        # nodes or live approval cards. _settle still accounts any last usage while the tasks unwind.
        self._close_nodes(wid, "cancelled", reason)
        task = self.tasks.get(wid)
        if task and not task.done() and task is not asyncio.current_task():
            task.cancel()
            try:
                await task
            except BaseException:
                pass
        # Tokens spent by nodes cut off mid-run still count.
        for nid, ctx in self.live.pop(wid, {}).items():
            self._account(wid, nid, ctx)
        self._close_nodes(wid, "cancelled", reason)
        self.db.log("workflow", f"Workflow #{wid} {status}: {reason}", None, workflow_id=wid)
        await self._deliver(wid)

    async def cancel(self, wid: int, reason: str | None = None) -> dict | None:
        await self._abort(wid, "cancelled", reason or say(self.db, "you cancelled it", "你取消了这个工作流"))
        return self.get(wid)

    async def _finished(self, wid: int) -> None:
        nodes = self.nodes(wid)
        if (self.get(wid) or {}).get("status") in FINAL:
            return
        if why := self.stop_reason(wid):
            await self._abort(wid, "failed", why)
            return
        bad = [n for n in nodes if n["status"] != "done"]
        wf = self.get(wid)
        labels = {"untrusted": int(bool(wf["untrusted"]) or any(n["untrusted"] for n in nodes)),
                  "tainted": int(bool(wf["tainted"]) or any(n["tainted"] for n in nodes))}
        if bad:
            err = "; ".join(f"{n['node_id']}: {n['error'] or n['status']}" for n in bad)[:500]
            self._set(wid, status="failed", error=err, finished=self.db.clock.now(), **labels)
        else:
            from .tools import RunContext
            ctx = RunContext(self.db, self.bus, self.agent.sentinel, self.agent.cfg.workspace, f'wf{wid}-review', None,
                             tainted=bool(labels['tainted']), untrusted_seen=bool(labels['untrusted']))
            ctx.stop_check = lambda: self._heartbeat(wid, '_review')
            self.live.setdefault(wid, {})['_review'] = ctx
            candidate = '\n\n'.join(n['result'] for n in self.leaves(wid))
            # The time each step was given; they may have run on different days, and the review on yet another.
            told = {n['node_id']: n['told_time'] or self.agent.now_text(n['started']) for n in nodes}
            ctx.told_time = next(iter(told.values())) if len(set(told.values())) == 1 else \
                '\n'.join(f'Step {nid}: {t}' for nid, t in told.items())
            try:
                final = await self.agent.checked_synthesis(ctx, wf['request'] or wf['title'], nodes, candidate)
            finally:
                self._account(wid, '_review', ctx)
                self.live.get(wid, {}).pop('_review', None)
            if why := self.stop_reason(wid):
                await self._abort(wid, 'failed', why)
                return
            self._set(wid, status="done", finished=self.db.clock.now(), final_result=final if final != candidate else '', **labels)
        self.db.log("workflow", f"Workflow #{wid} {self.get(wid)['status']}", None, workflow_id=wid)
        await self._deliver(wid)

    async def _deliver(self, wid: int) -> None:
        """Nobody is waiting on the result (no workflow_wait): hand it to the Deliverer, which re-checks it and
        sends it inside the push window."""
        wf = self.get(wid)
        if self.waiters.get(wid) or wf["status"] == "cancelled":  # someone reads it now / the user stopped it
            return
        from . import handoff
        text = self.report(wid, wrap=False)
        try:
            hid = handoff.submit(self.db, "workflow", wid, wf["title"], text, kind="done",
                                 untrusted=bool(wf["untrusted"]) or any(n["untrusted"] for n in self.nodes(wid)),
                                 tainted=True)
            await self.agent.deliverer.process(hid)
        except Exception as e:  # noqa: BLE001 - delivery problems must not undo the workflow's result
            self.db.log("workflow", f"Couldn't hand off workflow #{wid}: {e}", None, workflow_id=wid)

    # -- reading -----------------------------------------------------------------------------------
    def status_text(self, wid: int) -> str:
        wf = self.get(wid)
        lines = [f"Workflow #{wid} “{wf['title']}”: {wf['status']}"
                 + (f" ({wf['error']})" if wf["error"] else "")
                 + f" · tokens {self.used_tokens(wid)}/{wf['budget_tokens']}"]
        if wf["status"] == "waiting":
            lines.append("Waiting for the user to approve the plan in the chat.")
        for n in self.nodes(wid):
            dep = f" after {', '.join(n['depends_on'])}" if n["depends_on"] else ""
            lines.append(f"- {n['node_id']} [{n['status']}]{dep}: {n['task'][:100]}"
                         + (f" — {n['error']}" if n["error"] else ""))
        return "\n".join(lines)

    def report(self, wid: int, wrap: bool = True) -> str:
        """Status plus the results of the final steps (leaves)."""
        status = self.status_text(wid)
        if wrap and (self.get(wid)["untrusted"] or any(n["untrusted"] for n in self.nodes(wid))):
            status = wrap_untrusted(f"workflow:{wid}:status", status)
        parts = [status]
        wf = self.get(wid)
        if wf['final_result']:
            leaves = self.leaves(wid)
            label = leaves[0]['node_id'] if len(leaves) == 1 else 'workflow'
            body = wf['final_result']
            parts.append(f'Result of {label}:\n' + (wrap_untrusted(f'workflow:{wid}:review', body)
                                                   if wrap and wf['untrusted'] else body))
            return '\n\n'.join(parts)
        for n in self.leaves(wid):
            if n["status"] == "done":
                body = n["result"]
                parts.append(f"Result of {n['node_id']}:\n"
                             + (wrap_untrusted(f"workflow:{wid}:{n['node_id']}", body) if wrap and n["untrusted"]
                                else body))
        return "\n\n".join(parts)

    async def wait(self, wid: int, timeout: float) -> dict:
        self.waiters[wid] = self.waiters.get(wid, 0) + 1
        try:
            loop = asyncio.get_running_loop()
            end = loop.time() + max(0.0, timeout)
            while True:
                wf = self.get(wid)
                if wf["status"] in FINAL or wf["status"] == "waiting" or loop.time() >= end:
                    return wf
                await asyncio.sleep(0.05)
        finally:
            self.waiters[wid] -= 1
            if not self.waiters[wid]:
                self.waiters.pop(wid, None)
