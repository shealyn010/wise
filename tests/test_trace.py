"""Run traces: every model and tool call becomes a span, and the views point at loops, limits and cut results."""
from fastapi.testclient import TestClient

from conftest import ScriptedBrain, Stack, calls
from wisp import trace
from wisp.app import create_app
from wisp.brain import BrainReply


async def looping_run(cfg):
    """file_list three times with the same (empty) arguments, then an answer."""
    brain = ScriptedBrain([calls(('file_list', {})), calls(('file_list', {})), calls(('file_list', {})),
                           calls(('todo_list', {})), BrainReply('done')])
    s = Stack(cfg, brain)
    await s.agent.send(s.main, 'what files do I have')
    await s.idle()
    return s


async def test_model_and_tool_calls_become_spans(cfg):
    s = await looping_run(cfg)
    spans = s.db.all("SELECT * FROM spans ORDER BY id")
    run_id = spans[0]["run_id"]
    assert all(x["run_id"] == run_id and x["thread_id"] == s.main for x in spans)
    models = [x for x in spans if x["kind"] == "model"]
    tools = [x for x in spans if x["kind"] == "tool"]
    assert [t["name"] for t in tools] == ["file_list", "file_list", "file_list", "todo_list"]
    assert all(t["status"] == "ok" and t["sig"].startswith(t["name"]) for t in tools)
    assert len(models) >= 5 and models[0]["output"] == "→ file_list"
    assert {m["name"] for m in models} >= {"single"} and all(m["ms"] >= 0 for m in spans)


async def test_run_detail_flags_the_repeated_call(cfg):
    s = await looping_run(cfg)
    run_id = s.db.one("SELECT run_id FROM spans")["run_id"]
    d = trace.run_detail(s.db, run_id, cfg.max_steps)
    tools = [x for x in d["spans"] if x["kind"] == "tool" and x["name"] == "file_list"]
    assert [t["repeat"] for t in tools] == [1, 2, 3]
    repeat = next(f for f in d["flags"] if f["kind"] == "repeat")
    assert repeat["level"] == "red" and repeat["n"] == 3 and repeat["name"] == "file_list"
    assert not any(f["kind"] == "step_limit" for f in d["flags"])
    assert len(d["curve"]) == len([x for x in d["spans"] if x["kind"] == "model"])
    row = trace.runs(s.db)[0]
    assert row["run_id"] == run_id and row["max_repeat"] == 3 and row["tool_calls"] == 4
    assert row["origin"]["kind"] == "chat" and row["origin"]["thread_id"] == s.main


async def test_failures_refusals_and_the_step_limit_are_flagged(cfg):
    brain = ScriptedBrain([calls(('no_such_tool', {}))] + [calls(('file_list', {'n': i})) for i in range(20)])
    s = Stack(cfg, brain)
    await s.agent.send(s.main, 'go')
    await s.idle()
    run_id = s.db.one("SELECT run_id FROM spans")["run_id"]
    d = trace.run_detail(s.db, run_id, cfg.max_steps)
    kinds = {f["kind"] for f in d["flags"]}
    assert "error" in kinds and "step_limit" in kinds
    assert next(x for x in d["spans"] if x["name"] == "no_such_tool")["status"] == "error"


def test_a_call_repeated_after_compaction_is_marked(stack):
    db = stack.db

    class Ctx:
        run_id, thread_id, task_id, goal_id, steps = "r1", stack.main, None, None, 1
    trace.record(db, Ctx, "tool", "doc_read", 100.0, 5, sig="doc_read{}")
    db.insert("activity", ts=101.0, run_id="r1", kind="compact", summary="Cleared 1 earlier tool result(s)", detail={})
    trace.record(db, Ctx, "tool", "doc_read", 102.0, 5, sig="doc_read{}")
    d = trace.run_detail(db, "r1", 12)
    assert d["spans"][1].get("after_clear") and any(f["kind"] == "after_clear" for f in d["flags"])
    assert d["compacts"] == [101.0]


def test_workflow_trace_finds_the_critical_path_and_parallelism(stack):
    db = stack.db
    wid = db.insert("workflows", title="compare", status="done", created=0.0, finished=16.0)
    for nid, deps, a, b, tok in [("a", [], 0.0, 10.0, 100), ("b", [], 0.0, 4.0, 50), ("c", ["a", "b"], 10.0, 15.0, 30)]:
        db.insert("wf_nodes", workflow_id=wid, node_id=nid, task=f"step {nid}", depends_on=deps, status="done",
                  started=a, finished=b, tokens=tok, run_id=f"run-{nid}")
    t = trace.workflow_trace(db, wid)
    nodes = {n["node_id"]: n for n in t["nodes"]}
    assert (nodes["a"]["level"], nodes["b"]["level"], nodes["c"]["level"]) == (0, 0, 1)
    assert nodes["a"]["critical"] and nodes["c"]["critical"] and not nodes["b"]["critical"]
    m = t["metrics"]
    assert m["critical_seconds"] == 15.0 and m["total_seconds"] == 19.0 and m["parallelism"] == round(19 / 15, 2)
    assert m["wall_seconds"] == 15.0 and m["overhead_seconds"] == 0.0 and m["tokens"] == 180
    assert trace.origin(db, "run-b")["label"] == "compare · b"
    assert trace.workflow_trace(db, 999) is None


def test_old_spans_are_pruned(stack):
    class Ctx:
        run_id, thread_id, task_id, goal_id, steps = "old", None, None, None, 0
    trace.record(stack.db, Ctx, "tool", "x", 1.0, 1)
    trace.prune(stack.db, 1.0 + trace.KEEP_DAYS * 86400 + 1)
    assert stack.db.one("SELECT * FROM spans") is None


def test_runs_api(cfg):
    brain = ScriptedBrain([calls(('file_list', {})), BrainReply('done')])
    app = create_app(cfg, brain=brain)
    with TestClient(app, headers={"X-Wisp": "1"}) as c:
        main = next(t["id"] for t in c.get("/api/state").json()["threads"] if t["kind"] == "main")
        c.post(f"/api/threads/{main}/messages", json={"text": "files?"})
        import time
        for _ in range(100):
            runs = c.get("/api/runs").json()
            if runs and runs[0]["tool_calls"] >= 1 and runs[0]["model_calls"] >= 2:
                break
            time.sleep(0.05)
        run_id = runs[0]["run_id"]
        d = c.get(f"/api/runs/{run_id}").json()
        assert d["run_id"] == run_id and d["max_steps"] == cfg.max_steps and d["spans"]
        assert c.get("/api/runs/nope").status_code == 404
        assert c.get("/api/workflows/999/trace").status_code == 404
