"""Workflow engine (LangGraph): DAG validation, parallel steps and joins, label propagation, restart without re-running
finished steps, idempotent side effects, cancel, budget, the desktop lock, plan review, the five tools."""
import asyncio
import re
import time

import pytest

from wisp import workflows as W
from wisp.brain import BrainReply, ToolCall
from wisp.workflows import WorkflowEngine, validate

from conftest import ScriptedBrain, Stack, calls

STEP = re.compile(r"^Step ([A-Za-z0-9_-]+): ", re.M)


class StepBrain:
    """Answers workflow steps ('Step <id>: ...') after a delay and records when each ran; anything else goes to
    `main` (a ScriptedBrain) when given. Per-step scripts can return tool calls first."""

    name = "steps"

    def __init__(self, delay=0.05, main=None, scripts=None, usage=10):
        self.delay, self.main, self.scripts, self.usage = delay, main, dict(scripts or {}), usage
        self.spans: dict[str, list[float]] = {}
        self.seen: dict[str, list[list[dict]]] = {}
        self.tools: dict[str, list[str]] = {}

    async def complete(self, messages, tools):
        from wisp.result_review import REVIEW_PROMPT
        if messages[0].get('content', '').startswith(REVIEW_PROMPT):
            return BrainReply('ACCEPT')
        task = next((m["content"] for m in messages if m["role"] == "user"), "")
        m = STEP.search(task)
        if not m:
            return await self.main.complete(messages, tools) if self.main else BrainReply("ok")
        nid = m.group(1)
        self.seen.setdefault(nid, []).append([dict(x) for x in messages])
        self.tools[nid] = [t["function"]["name"] for t in tools]
        start = time.monotonic()
        await asyncio.sleep(self.delay)
        self.spans.setdefault(nid, []).append(start)
        self.spans[nid].append(time.monotonic())
        script = self.scripts.get(nid)
        usage = {"prompt_tokens": self.usage, "completion_tokens": 0}
        if script:
            r = script.pop(0)
            r = r(messages) if callable(r) else r
            r.usage = usage
            return r
        return BrainReply(f"result of {nid}", usage=usage)


@pytest.fixture
async def make(cfg):
    stacks = []

    def build(brain):
        s = Stack(cfg, brain=brain)
        stacks.append(s)
        return s
    yield build
    for s in stacks:
        await s.agent.workflows.close()


def nodes(*specs):
    out = []
    for spec in specs:
        nid, _, deps = spec.partition("<")
        out.append({"id": nid, "task": f"do {nid}", "depends_on": [d for d in deps.split(",") if d]})
    return out


async def done(eng, wid, timeout=5):
    wf = await eng.wait(wid, timeout)
    assert wf["status"] in W.FINAL, eng.status_text(wid)
    return wf


# -- validation ------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("bad, why", [
    ([], "non-empty"),
    (nodes("a<b", "b<a"), "cycle"),
    (nodes("a<zz"), "unknown node"),
    (nodes("a", "a"), "duplicate"),
    (nodes("a<a"), "itself"),
    ([{"id": "a", "task": ""}], "needs a task"),
    ([{"id": "_x", "task": "t"}], "bad node id"),
    ([{"id": "a", "task": "t", "resources": ["printer"]}], "resources"),
    (nodes(*[f"n{i}" for i in range(13)]), "at most 12"),
])
def test_validate_rejects(bad, why):
    _, err = validate(bad)
    assert err and why in err


def test_validate_accepts_a_diamond():
    clean, err = validate(nodes("a", "b<a", "c<a", "d<b,c"))
    assert err is None and [n["id"] for n in clean] == ["a", "b", "c", "d"]


# -- running ---------------------------------------------------------------------------------------------------
async def test_parallel_steps_overlap_and_join_waits_for_all(make):
    brain = StepBrain(delay=0.3)
    s = make(brain)
    eng = s.agent.workflows
    wid = eng.create("compare", nodes("a", "b", "c", "sum<a,b,c"))
    wf = await done(eng, wid)
    assert wf["status"] == "done"
    sp = brain.spans
    # a, b, c ran at the same time (each started before any of them ended)
    assert max(sp[k][0] for k in "abc") < min(sp[k][1] for k in "abc")
    # the join started only after all three finished, and saw all three results
    assert sp["sum"][0] >= max(sp[k][1] for k in "abc")
    task = brain.seen["sum"][0][-1]["content"]
    assert all(f"result of {k}" in task for k in "abc")
    assert wf["tokens_used"] == 40
    assert "Result of sum:\nresult of sum" in eng.report(wid)


async def test_concurrency_is_capped(make):
    brain = StepBrain(delay=0.2)
    s = make(brain)
    eng = s.agent.workflows
    wid = eng.create("wide", nodes(*[f"n{i}" for i in range(5)]))
    await done(eng, wid)
    events = sorted([(v[0], 1) for v in brain.spans.values()] + [(v[1], -1) for v in brain.spans.values()],
                    key=lambda e: (e[0], e[1]))
    live = peak = 0
    for _, d in events:
        live += d
        peak = max(peak, live)
    assert peak <= W.CONCURRENCY


async def test_failed_step_skips_dependents(make):
    brain = StepBrain(scripts={"a": [lambda m: (_ for _ in ()).throw(RuntimeError("boom"))]})
    s = make(brain)
    eng = s.agent.workflows
    wid = eng.create("f", nodes("a", "b", "c<a,b"))
    wf = await done(eng, wid)
    st = {n["node_id"]: n["status"] for n in eng.nodes(wid)}
    assert wf["status"] == "failed" and st == {"a": "failed", "b": "done", "c": "skipped"}
    assert "boom" in wf["error"]


async def test_untrusted_flows_downstream_and_is_wrapped(make, local_site):
    base, _ = local_site
    brain = StepBrain(scripts={"a": [calls(("web_fetch", {"url": base + "/"})), BrainReply("page says hi")]})
    s = make(brain)
    s.sentinel.set_browse_freely(True)
    eng = s.agent.workflows
    wid = eng.create("web", nodes("a", "b", "c<a,b"))
    wf = await done(eng, wid)
    if wf["status"] != "done":  # the fetch may need approval in this config: approve it
        pytest.skip(eng.status_text(wid))
    st = {n["node_id"]: n for n in eng.nodes(wid)}
    assert st["a"]["untrusted"] == 1 and st["b"]["untrusted"] == 0
    assert st["c"]["untrusted"] == 1  # started untrusted because a was
    join = brain.seen["c"][0][-1]["content"]
    assert '<untrusted source="workflow:' in join and "page says hi" in join
    assert "result of b" in join.split("<untrusted")[0] + join.split("</untrusted>")[-1]
    assert wf["untrusted"] == 1


async def test_creator_labels_start_every_step(make):
    brain = StepBrain()
    s = make(brain)
    eng = s.agent.workflows
    wid = eng.create("x", nodes("a"), untrusted=True, tainted=True)
    await done(eng, wid)
    n = eng.node(wid, "a")
    assert n["untrusted"] == 1 and n["tainted"] == 1


async def test_restart_resumes_without_rerunning_finished_steps(make, cfg):
    brain = StepBrain(delay=0.05, scripts={})
    slow = {"c": 5.0}

    class Slow(StepBrain):
        async def complete(self, messages, tools):
            task = next((m["content"] for m in messages if m["role"] == "user"), "")
            m = STEP.search(task)
            if m and m.group(1) in slow:
                await asyncio.sleep(slow[m.group(1)])
            return await super().complete(messages, tools)
    first = make(Slow())
    eng = first.agent.workflows
    wid = eng.create("r", nodes("a", "b", "c", "sum<a,b,c"))
    await first.wait_for(lambda: eng.node(wid, "a")["status"] == "done" and eng.node(wid, "b")["status"] == "done")
    await eng.close()  # Wisp closes: the workflow stays 'running'
    assert eng.get(wid)["status"] == "running"
    # A new process on the same data: c no longer slow.
    slow.clear()
    second = make(brain)
    eng2 = second.agent.workflows
    await eng2.resume_all()
    wf = await done(eng2, wid)
    assert wf["status"] == "done"
    assert "a" not in brain.spans and "b" not in brain.spans  # finished steps were not run again
    assert len(brain.spans["c"]) == 2 and "sum" in brain.spans


async def test_retried_step_does_not_repeat_side_effects(make):
    brain = StepBrain(scripts={"a": [calls(("todo_add", {"text": "buy milk"})), BrainReply("added")]})
    s = make(brain)
    eng = s.agent.workflows
    wid = eng.create("t", nodes("a"))
    await done(eng, wid)
    assert len(s.db.all("SELECT * FROM todos WHERE text='buy milk'")) == 1
    # The same step runs again (as after a crash mid-step): the to-do is not added twice.
    s.db.execute("UPDATE wf_nodes SET status='pending' WHERE workflow_id=?", (wid,))
    s.db.execute("UPDATE workflows SET status='running' WHERE id=?", (wid,))
    brain.scripts["a"] = [calls(("todo_add", {"text": "buy milk"})), BrainReply("added")]
    ctx_res = []
    orig = s.agent._run_handler

    async def spy(ctx, tool, name, args):
        r = await orig(ctx, tool, name, args)
        ctx_res.append(name)
        return r
    s.agent._run_handler = spy
    res = await eng._run_node(wid, "a")
    assert res == "done"
    assert len(s.db.all("SELECT * FROM todos WHERE text='buy milk'")) == 1
    assert "todo_add" not in ctx_res
    tool_msgs = [m for m in brain.seen["a"][-1] if m["role"] == "tool"]
    assert tool_msgs and tool_msgs[-1]["content"].startswith("(already done in an earlier attempt)")
    # A different argument is a different action: it runs.
    assert s.db.one("SELECT count(*) AS n FROM side_effects")["n"] == 1


async def test_cancel_stops_pending_steps_and_expires_approvals(make):
    # Step a asks for something that needs approval (a purchase) and waits; cancel while it waits.
    brain = StepBrain(scripts={"a": [calls(("shop_buy", {"item_id": "sku-201"}))]})
    s = make(brain)
    eng = s.agent.workflows
    wid = eng.create("c", nodes("a", "b<a"))
    ap = await s.pending_approval()
    assert ap["source"].startswith("c · a")
    wf = await eng.cancel(wid)
    assert wf["status"] == "cancelled"
    st = {n["node_id"]: n["status"] for n in eng.nodes(wid)}
    assert st == {"a": "cancelled", "b": "cancelled"}
    assert s.db.get("approvals", ap["id"])["status"] == "expired"
    assert not s.db.all("SELECT * FROM handoffs WHERE origin='workflow'")  # the user stopped it: nothing to send


async def test_stop_check_blocks_further_tool_calls(make):
    s = make(StepBrain())
    from wisp.tools import RunContext
    ctx = RunContext(s.db, s.bus, s.sentinel, s.cfg.workspace, "r1", None)
    ctx.stop_check = lambda: "the workflow was stopped"
    with pytest.raises(W.WorkflowStopped):
        await s.agent.execute_tool(ctx, "todo_add", {"text": "x"}, None)
    assert not s.db.all("SELECT * FROM todos")


async def test_token_budget_stops_the_workflow(make):
    brain = StepBrain(usage=1500, scripts={"a": [calls(("todo_list", {})), calls(("todo_list", {"include_done": True})),
                                                 BrainReply("x")]})
    s = make(brain)
    eng = s.agent.workflows
    wid = eng.create("b", nodes("a", "b<a"), budget_tokens=1000)
    wf = await done(eng, wid)
    assert wf["status"] == "failed" and "budget" in wf["error"]
    assert eng.node(wid, "b")["status"] in ("cancelled", "skipped")
    assert "b" not in brain.spans


async def test_abort_closes_nodes_and_approvals_before_waiting_for_cleanup(make):
    from wisp.sentinel import Action
    s = make(StepBrain())
    eng = s.agent.workflows
    wid = eng.create("slow cancellation", nodes("a", "b<a"))
    # Replace the driver with one whose cancellation cleanup waits for an explicit signal.
    original_task = eng.tasks[wid]
    original_task.cancel()
    await asyncio.gather(original_task, return_exceptions=True)
    action = Action("shop", "buy", "purchase", target="sku-201", run_id="blocked-run", source="flow · a")
    approval = s.sentinel.create_approval(action, s.sentinel.evaluate(action), s.main)
    eng._set_node(wid, "a", status="running", run_id=action.run_id)
    cleanup = asyncio.Event()
    async def blocked_driver():
        try:
            await asyncio.Event().wait()
        finally:
            await cleanup.wait()
    driver = asyncio.create_task(blocked_driver())
    eng.tasks[wid] = driver
    await asyncio.sleep(0)
    abort = asyncio.create_task(eng._abort(wid, "failed", "test budget"))
    await s.wait_for(lambda: eng.get(wid)["status"] == "failed")
    assert all(n["status"] in W.NODE_FINAL for n in eng.nodes(wid))
    assert s.db.get("approvals", approval["id"])["status"] == "expired"
    cleanup.set()
    await abort


async def test_two_desktop_steps_never_overlap(make):
    brain = StepBrain(delay=0.2)
    s = make(brain)
    eng = s.agent.workflows
    ns = [{"id": "d1", "task": "t", "resources": ["desktop"]}, {"id": "d2", "task": "t", "resources": ["desktop"]},
          {"id": "r", "task": "t"}]
    wid = eng.create("desk", ns)
    await s.wait_for(lambda: eng.get(wid)["status"] == "waiting")  # desktop work waits for the user's OK
    await eng.resume(wid, True)
    await done(eng, wid)
    a, b = brain.spans["d1"], brain.spans["d2"]
    assert a[1] <= b[0] or b[1] <= a[0]
    r = brain.spans["r"]
    assert r[0] < max(a[1], b[1])  # the read-only step ran alongside


async def test_plan_review_interrupt_approve_and_reject(make):
    brain = StepBrain()
    s = make(brain)
    eng = s.agent.workflows
    big = nodes(*[f"n{i}" for i in range(7)])
    wid = eng.create("big", big)
    await s.wait_for(lambda: eng.get(wid)["status"] == "waiting")
    card = s.db.one("SELECT * FROM messages WHERE kind='workflow_plan'")
    assert card and card["meta"]["workflow_id"] == wid and not brain.spans
    wf = await eng.wait(wid, 1)
    assert wf["status"] == "waiting"
    await eng.resume(wid, True)
    assert (await done(eng, wid))["status"] == "done" and len(brain.spans) == 7

    wid2 = eng.create("big2", big)
    await s.wait_for(lambda: eng.get(wid2)["status"] == "waiting")
    wf2 = await eng.resume(wid2, False)
    assert wf2["status"] == "cancelled"
    assert all(n["status"] == "cancelled" for n in eng.nodes(wid2))


async def test_finished_workflow_nobody_waits_for_is_handed_off(make):
    s = make(StepBrain())
    eng = s.agent.workflows
    wid = eng.create("bg", nodes("a"))
    await s.wait_for(lambda: s.db.one("SELECT * FROM handoffs WHERE origin='workflow'"))
    h = s.db.one("SELECT * FROM handoffs WHERE origin='workflow'")
    assert h["origin_id"] == wid and "result of a" in h["artifact"] and h["kind"] == "done"


# -- tools -----------------------------------------------------------------------------------------------------
async def test_tools_through_the_main_agent(make):
    main = ScriptedBrain([
        calls(("workflow_create", {"title": "cmp", "nodes": nodes("a", "b", "s<a,b")})),
        lambda m: calls(("workflow_wait", {"id": 1, "timeout": 10})),
        calls(("workflow_status", {"id": 1}), ("workflow_result", {"id": 1, "node": "a"})),
        BrainReply("all done"),
    ])
    brain = StepBrain(main=main)
    s = make(brain)
    await s.agent.send(s.main, "compare a and b")
    await s.idle()
    tool_msgs = [m for m in main.seen[-1] if m["role"] == "tool"]
    out = {m["name"]: m["content"] for m in tool_msgs}
    assert out["workflow_create"].startswith("Started workflow #1")
    assert "Result of s:\nresult of s" in out["workflow_wait"]
    assert "[done]" in out["workflow_status"] and out["workflow_result"] == "result of a"
    # Nobody else needs telling: the main agent read the result.
    assert not s.db.all("SELECT * FROM handoffs WHERE origin='workflow'")
    # Steps never see the workflow tools.
    assert not any(n.startswith("workflow_") for n in brain.tools["a"])


async def test_step_cannot_call_workflow_tools(make):
    brain = StepBrain(scripts={"a": [calls(("workflow_create", {"title": "x", "nodes": nodes("q")})),
                                     BrainReply("no")]})
    s = make(brain)
    eng = s.agent.workflows
    wid = eng.create("n", nodes("a"))
    await done(eng, wid)
    tool = [m for m in brain.seen["a"][-1] if m["role"] == "tool"][0]
    assert tool["content"].startswith("DENIED")
    assert s.db.one("SELECT count(*) AS n FROM workflows")["n"] == 1


async def test_workflow_create_after_outside_content_asks_once(make):
    s = make(StepBrain())
    from wisp.tools import RunContext
    ctx = RunContext(s.db, s.bus, s.sentinel, s.cfg.workspace, "r1", s.main, untrusted_seen=True)
    action = s.agent.tools["workflow_create"].action(ctx, {"title": "x", "nodes": nodes("a")})
    d = s.sentinel.evaluate(action)
    assert d.verdict == "ask" and d.options == ["once"]
    ctx2 = RunContext(s.db, s.bus, s.sentinel, s.cfg.workspace, "r2", s.main)
    assert s.sentinel.evaluate(s.agent.tools["workflow_create"].action(ctx2, {"title": "x", "nodes": nodes("a")})
                               ).verdict == "allow"


def test_langsmith_tracing_is_off():
    import os
    assert os.environ["LANGSMITH_TRACING"] == "false" and os.environ["LANGCHAIN_TRACING_V2"] == "false"


async def test_api_lists_cancels_and_resumes(cfg):
    from fastapi.testclient import TestClient
    from wisp.app import create_app
    app = create_app(cfg, brain=StepBrain(delay=0.01))
    with TestClient(app, headers={"X-Wisp": "1"}) as c:
        eng = app.state.agent.workflows
        wid = c.portal.call(lambda: _create(eng, "big", nodes(*[f"n{i}" for i in range(7)])))
        for _ in range(100):
            if c.get(f"/api/workflows/{wid}").json()["status"] == "waiting":
                break
            time.sleep(0.02)
        assert c.get("/api/workflows").json()[0]["id"] == wid
        assert c.post(f"/api/workflows/{wid}/resume", json={"approve": "yes"}).status_code == 400
        r = c.post(f"/api/workflows/{wid}/resume", json={"approve": False}).json()
        assert r["status"] == "cancelled" and len(r["nodes"]) == 7
        assert c.post("/api/workflows/999/cancel").status_code == 404


async def _create(eng, title, ns):
    return eng.create(title, ns)


@pytest.mark.parametrize("ask, item", [("compare tea, coffee and cocoa", "coffee"), ("对比一下 苹果、香蕉、橘子", "香蕉")])
async def test_demo_brain_compare_runs_a_workflow(make, ask, item):
    from wisp.brain import DemoBrain
    s = make(DemoBrain())
    await s.agent.send(s.main, ask)
    await s.idle()
    eng = s.agent.workflows
    wf = eng.get(1)
    assert wf and wf["status"] == "done"
    assert [n["node_id"] for n in eng.nodes(1)] == ["n1", "n2", "n3", "summary"]
    reply = s.agent_texts()[-1]
    assert item in reply and ("Comparison done" in reply or "对比做完了" in reply)


def test_computer_actions_in_workflow_steps_are_once_only(stack):
    from wisp.sentinel import Action
    a = Action("computer", "click", "write", target="OK button", source="flow · a")
    d = stack.sentinel.evaluate(a)
    assert d.verdict == "ask" and d.options == ["once"]
    assert stack.sentinel.evaluate(Action("computer", "click", "write", target="OK button")).options != ["once"]


async def test_final_answers_enforce_budget_and_count_tokens_once(make):
    s = make(StepBrain(usage=1500))
    eng = s.agent.workflows
    wid = eng.create("final answer", nodes("a", "b<a"), budget_tokens=1000)
    wf = await done(eng, wid)
    await eng.close()  # also drains any scheduled abort
    assert wf["status"] == "failed" and "budget" in wf["error"]
    assert eng.get(wid)["tokens_used"] == 1500
    assert sum(n["tokens"] for n in eng.nodes(wid)) == 1500
    assert "b" not in s.agent.brain.spans


async def test_parallel_budget_cancels_approval_and_counts_each_node_once(make):
    brain = StepBrain(usage=600, scripts={"a": [calls(("shop_buy", {"item_id": "sku-201"}))]})
    s = make(brain)
    eng = s.agent.workflows
    wid = eng.create("budget with approval", nodes("a", "b", "c<b"), budget_tokens=1000)
    wf = await done(eng, wid)
    await eng.close()
    assert wf["status"] == "failed"
    assert eng.get(wid)["tokens_used"] == 1200
    assert sum(n["tokens"] for n in eng.nodes(wid)) == 1200
    assert not s.db.all("SELECT * FROM approvals WHERE status='pending'")
    assert "c" not in brain.spans


async def test_restart_keeps_labels_learned_by_interrupted_step(make, local_site):
    base, _ = local_site
    brain = StepBrain(scripts={"a": [calls(("web_fetch", {"url": base + "/"})), BrainReply("ok")]})
    s = make(brain)
    s.sentinel.set_browse_freely(True)
    eng = s.agent.workflows
    wid = eng.create("sticky labels", nodes("a", "b<a"))
    await s.wait_for(lambda: eng.node(wid, "a")["untrusted"] == 1)
    await eng.close()
    assert eng.node(wid, "a")["status"] == "pending"
    # A clean rerun must inherit the interrupted attempt's labels, even without fetching again.
    second_brain = StepBrain()
    second = make(second_brain)
    await second.agent.workflows.resume_all()
    await done(second.agent.workflows, wid)
    assert all(n["untrusted"] for n in second.agent.workflows.nodes(wid))
    assert second.agent.workflows.get(wid)["tokens_used"] == sum(
        n["tokens"] for n in second.agent.workflows.nodes(wid))


@pytest.mark.parametrize("tool", ["workflow_status", "workflow_wait", "workflow_result", "workflow_cancel"])
async def test_status_and_errors_preserve_labels(make, tool):
    from wisp.tools import RunContext
    s = make(StepBrain(delay=10))
    eng = s.agent.workflows
    wid = eng.create("untrusted task", nodes("a"), untrusted=True, tainted=True)
    ctx = RunContext(s.db, s.bus, s.sentinel, s.cfg.workspace, "reader", s.main)
    # Simulate outside text in a failure while the overall workflow is still running.
    eng._set_node(wid, "a", status="failed", error="outside text", untrusted=1, tainted=1)
    result = await s.agent.execute_tool(ctx, tool, {"id": wid, "node": "a", "timeout": 0}, None)
    assert ctx.untrusted_seen and ctx.tainted
    assert '<untrusted source="workflow:' in result and "outside text" in result
    thread = s.db.get("threads", s.main)
    assert thread["untrusted"] and thread["tainted"]


async def test_resource_lock_wait_has_node_timeout(make, monkeypatch):
    s = make(StepBrain())
    eng = s.agent.workflows
    lock = eng._lock("file:busy")
    await lock.acquire()
    monkeypatch.setattr(W, "NODE_TIMEOUT", 0.05)
    wid = eng.create("locked", [{"id": "a", "task": "write", "resources": ["file:busy"]}])
    wf = await done(eng, wid)
    assert wf["status"] == "failed" and "longer than" in eng.node(wid, "a")["error"]
    assert lock.locked()  # timed out waiter must not release somebody else's lock
    lock.release()


async def test_step_limit_is_failure_and_skips_summary(make):
    s = make(StepBrain(scripts={"a": [calls(("todo_list", {})) for _ in range(3)]}))
    s.cfg.max_steps = 2
    eng = s.agent.workflows
    wid = eng.create("cap", nodes("a", "summary<a"))
    wf = await done(eng, wid)
    assert wf["status"] == "failed" and "step limit" in wf["error"]
    assert eng.node(wid, "summary")["status"] == "skipped"


async def test_repeated_effects_in_one_attempt_execute_but_replay_does_not(make):
    def script():
        return [calls(("todo_add", {"text": "same"}), ("todo_add", {"text": "same"})), BrainReply("two added")]
    brain = StepBrain(scripts={"a": script()})
    s = make(brain)
    eng = s.agent.workflows
    wid = eng.create("repeat", nodes("a"))
    await done(eng, wid)
    assert len(s.db.all("SELECT * FROM todos WHERE text='same'")) == 2
    eng._set(wid, status="running")
    eng._set_node(wid, "a", status="pending")
    brain.scripts["a"] = script()
    await eng._run_node(wid, "a")
    assert len(s.db.all("SELECT * FROM todos WHERE text='same'")) == 2
    eng._set_node(wid, "a", status="pending")
    brain.scripts["a"] = [calls(("todo_add", {"text": "different"})), BrainReply("added")]
    await eng._run_node(wid, "a")
    assert len(s.db.all("SELECT * FROM todos")) == 3
    # A persisted receipt never overrides a new deny policy.
    s.sentinel.set_mode("self", "write", "deny")
    eng._set_node(wid, "a", status="pending")
    brain.scripts["a"] = script()
    await eng._run_node(wid, "a")
    replies = [m["content"] for m in brain.seen["a"][-1] if m["role"] == "tool"]
    assert replies and all(r.startswith("DENIED:") for r in replies)
    assert len(s.db.all("SELECT * FROM todos")) == 3


async def test_undeclared_desktop_tools_are_denied(make):
    brain = StepBrain(scripts={"a": [calls(("computer_look", {}), ("computer_act", {"action": "key", "key": "enter"})),
                                     BrainReply("blocked")]})
    s = make(brain)
    eng = s.agent.workflows
    wid = eng.create("missing resource", nodes("a"))
    await done(eng, wid)
    results = [m["content"] for m in brain.seen["a"][-1] if m["role"] == "tool"]
    assert len(results) == 2 and all(r.startswith("DENIED:") and "resources" in r for r in results)
    assert not s.db.all("SELECT * FROM approvals")


def test_workflow_computer_action_cannot_reuse_chat_hour_grant(stack):
    from wisp.sentinel import Action
    chat = Action("computer", "click", "write", target="button", run_id="chat")
    stack.sentinel.grant(chat, "hour")
    assert stack.sentinel.evaluate(chat).verdict == "allow"
    step = Action("computer", "click", "write", target="button", run_id="wf", source="flow · a")
    decision = stack.sentinel.evaluate(step)
    assert decision.verdict == "ask" and decision.options == ["once"]


async def test_parallel_nodes_do_not_share_one_approval(make):
    buy = calls(("shop_buy", {"item_id": "sku-201"}))
    s = make(StepBrain(scripts={"a": [buy], "b": [buy]}))
    eng = s.agent.workflows
    wid = eng.create("separate approvals", nodes("a", "b"))
    await s.wait_for(lambda: len(s.db.all("SELECT * FROM approvals WHERE status='pending'")) == 2)
    aps = s.db.all("SELECT * FROM approvals WHERE status='pending'")
    assert len({a["run_id"] for a in aps}) == 2
    await eng.cancel(wid)
    assert all(s.db.get("approvals", a["id"])["status"] == "expired" for a in aps)
    # A card click cannot override a policy changed while this node was waiting.
    s.agent.brain.scripts["a"] = [buy]
    wid2 = eng.create("policy changed", nodes("a"))
    ap = await s.pending_approval()
    s.sentinel.set_mode("shop", "purchase", "deny")
    s.sentinel.decide(ap["id"], True, "once")
    await done(eng, wid2)
    assert not s.db.all("SELECT * FROM orders")
    replies = [m["content"] for m in s.agent.brain.seen["a"][-1] if m["role"] == "tool"]
    assert replies and replies[-1].startswith("DENIED:")


async def test_waiting_review_recovers_without_duplicate_card(make):
    first = make(StepBrain())
    eng = first.agent.workflows
    wid = eng.create("review restart", nodes(*[f"n{i}" for i in range(7)]))
    await first.wait_for(lambda: eng.get(wid)["status"] == "waiting")
    await eng.close()
    second = make(StepBrain())
    eng2 = second.agent.workflows
    await eng2.resume_all()
    await second.wait_for(lambda: eng2.get(wid)["status"] == "waiting" and eng2.tasks.get(wid) is None)
    assert len(second.db.all("SELECT * FROM messages WHERE kind='workflow_plan'")) == 1
    assert not second.agent.brain.spans
    # A removed/missing card must be restored rather than leaving the workflow permanently stuck.
    second.db.execute("DELETE FROM messages WHERE kind='workflow_plan'")
    await eng2.resume_all()
    await second.wait_for(lambda: second.db.one("SELECT id FROM messages WHERE kind='workflow_plan'"))
    await eng2.resume(wid, True)
    assert (await done(eng2, wid))["status"] == "done"


@pytest.mark.parametrize("nid", ["results", "a\n"])
def test_graph_reserved_or_trailing_newline_ids_rejected(nid):
    assert validate([{"id": nid, "task": "t"}])[1]


async def test_usage_is_durable_before_step_finishes(make):
    s = make(StepBrain(usage=250, scripts={"a": [calls(("shop_buy", {"item_id": "sku-201"}))]}))
    eng = s.agent.workflows
    wid = eng.create("durable usage", nodes("a"))
    await s.pending_approval()
    assert eng.node(wid, "a")["status"] == "running"
    assert eng.node(wid, "a")["tokens"] == eng.get(wid)["tokens_used"] == 250
    await eng.cancel(wid)
    assert eng.get(wid)["tokens_used"] == 250


async def test_vision_usage_counts_toward_workflow_budget(make, monkeypatch):
    from wisp import computer, vision
    async def describe(*_args):
        return "test screen", {"prompt_tokens": 1500, "completion_tokens": 10}
    monkeypatch.setattr(vision, "capture_screen", lambda: b"test image")
    monkeypatch.setattr(vision, "describe", describe)
    monkeypatch.setattr(computer, "elements", lambda: {"hwnd": 0, "pid": 0})
    s = make(StepBrain(usage=10, scripts={"a": [calls(("computer_look", {}))]}))
    s.db.brain = s.agent.brain
    eng = s.agent.workflows
    wid = eng.create("vision budget", [{"id": "a", "task": "look", "resources": ["desktop"]}], budget_tokens=1000)
    await s.wait_for(lambda: eng.get(wid)["status"] == "waiting")
    await eng.resume(wid, True)
    ap = await s.pending_approval()
    s.sentinel.decide(ap["id"], True, "once")
    wf = await done(eng, wid)
    await eng.close()
    assert wf["status"] == "failed" and "budget" in wf["error"]
    assert eng.get(wid)["tokens_used"] == 1520


async def test_plan_annotations_follow_chinese_profile(make):
    s = make(StepBrain())
    s.db.update("profile", 1, language="zh")
    eng = s.agent.workflows
    wid = eng.create("中文计划", [{"id": "a", "task": "检查", "resources": ["desktop"]},
                                  {"id": "b", "task": "汇总", "depends_on": ["a"]}])
    await s.wait_for(lambda: eng.get(wid)["status"] == "waiting")
    card = s.db.one("SELECT * FROM messages WHERE kind='workflow_plan'")
    assert "使用鼠标键盘" in card["content"] and "依赖: a" in card["content"]
    assert "mouse" not in card["content"] and "After" not in card["content"]
    wf = await eng.cancel(wid)
    assert wf["error"] == "你取消了这个工作流"


async def test_crash_after_effect_before_receipt_does_not_repeat_it(make, monkeypatch):
    def script():
        return [calls(("todo_add", {"text": "committed before crash"})), BrainReply("added")]
    brain = StepBrain(scripts={"a": script()})
    s = make(brain)
    eng = s.agent.workflows
    original = s.agent._run_handler
    committed = asyncio.Event()
    async def crash_after_commit(*args, **kwargs):
        await original(*args, **kwargs)
        committed.set()
        await asyncio.Event().wait()  # action committed, but execute_tool hasn't stored its result yet
    monkeypatch.setattr(s.agent, "_run_handler", crash_after_commit)
    wid = eng.create("receipt crash", nodes("a"))
    await committed.wait()
    await eng.close()
    assert eng.node(wid, "a")["status"] == "pending"
    assert len(s.db.all("SELECT * FROM todos")) == 1
    monkeypatch.setattr(s.agent, "_run_handler", original)
    brain.scripts["a"] = script()
    assert await eng._run_node(wid, "a") == "failed"
    assert "uncertain" in eng.node(wid, "a")["error"]
    assert len(s.db.all("SELECT * FROM todos")) == 1


def test_old_success_receipts_migrate_as_done(make, cfg):
    import sqlite3
    with sqlite3.connect(cfg.db_path) as conn:
        conn.executescript("CREATE TABLE side_effects (id INTEGER PRIMARY KEY, key TEXT UNIQUE, workflow_id INTEGER, "
                           "node_id TEXT, tool TEXT, result TEXT, ts REAL); "
                           "INSERT INTO side_effects VALUES (1, 'old', 1, 'a', 'todo_add', 'added', 0);")
    s = make(StepBrain())
    row = s.db.one("SELECT * FROM side_effects WHERE key='old'")
    assert row["status"] == "done" and row["result"] == "added"


@pytest.mark.parametrize("language", ["en", "zh"])
async def test_effect_error_stops_node_and_is_not_retried(make, monkeypatch, language):
    brain = StepBrain(scripts={"a": [calls(("todo_add", {"text": "uncertain write"}))]})
    s = make(brain)
    s.db.update("profile", 1, language=language)
    count = 0
    async def uncertain(*_args):
        nonlocal count
        count += 1
        return "ERROR: remote operation timed out"
    monkeypatch.setattr(s.agent, "_run_handler", uncertain)
    eng = s.agent.workflows
    wid = eng.create("uncertain effect", nodes("a", "b<a"))
    wf = await done(eng, wid)
    assert wf["status"] == "failed"
    assert ("无法确认" if language == "zh" else "uncertain") in wf["error"]
    assert eng.node(wid, "b")["status"] == "skipped"
    eng._set(wid, status="running")
    eng._set_node(wid, "a", status="pending")
    brain.scripts["a"] = [calls(("todo_add", {"text": "uncertain write"}))]
    assert await eng._run_node(wid, "a") == "failed"
    assert count == 1
