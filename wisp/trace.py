"""Run traces: one span per model call and per tool call, and the views the Runs page draws from them.

An agent run is ten to forty steps in under a minute; reading the activity log by hand can't keep up. Spans record,
per step, who thought (executor / planner and why), what was called with which arguments, how long it took, what
came back (a short preview, already redacted), and the prompt size. The views then point at where a run went wrong:
the same call repeated, the step limit reached, escalations, refusals, cut results, the prompt growing.
Previews are local, like the rest of the database; arguments are shown as describe_args shows them elsewhere.
"""
from __future__ import annotations

import re
from typing import Any

KEEP_DAYS = 30
PREVIEW = 400
VERDICT = re.compile(r"^\s*(ACCEPT|REJECT)\b\s*:?\s*")  # the reply of a result review or acceptance check


def record(db, ctx, kind: str, name: str, started: float, ms: float, *, status: str = "ok", sig: str = "",
           input: str = "", output: str = "", usage: dict | None = None, cached: int = 0, **detail: Any) -> None:
    usage = usage or {}
    db.insert("spans", run_id=ctx.run_id, thread_id=ctx.thread_id, task_id=ctx.task_id, goal_id=ctx.goal_id,
              step=ctx.steps, kind=kind, name=name, started=started, ms=max(int(ms), 0), status=status, sig=sig,
              input=preview(input), output=preview(output),
              prompt_tokens=int(usage.get("prompt_tokens", 0) or 0),
              completion_tokens=int(usage.get("completion_tokens", 0) or 0), cached_tokens=int(cached or 0),
              detail=detail)


def preview(value: Any) -> str:
    """The first PREVIEW characters, saying so when there was more: the Runs page shows this as "the result"."""
    text = str(value)
    return text if len(text) <= PREVIEW else text[:PREVIEW] + f"\n…(preview: first {PREVIEW} of {len(text)} characters)"


def prune(db, now: float) -> None:
    db.execute("DELETE FROM spans WHERE started < ?", (now - KEEP_DAYS * 86400,))


def tool_status(result: str) -> str:
    if result.startswith("ERROR"):
        return "error"
    if result.startswith(("DENIED", "NOT ALLOWED")):
        return "denied"
    return "ok"


def origin(db, run_id: str, thread_id=None, task_id=None, goal_id=None) -> dict:
    """What started the run: a workflow step, a background task, a goal, or a conversation."""
    node = db.one("SELECT n.workflow_id, n.node_id, n.task, w.title FROM wf_nodes n "
                  "JOIN workflows w ON w.id = n.workflow_id WHERE n.run_id = ?", (run_id,))
    if node:  # a sub-agent: its request is the step it was given
        return {"kind": "workflow", "workflow_id": node["workflow_id"], "node_id": node["node_id"],
                "label": f"{node['title']} · {node['node_id']}", "task": node["task"][:PREVIEW]}
    if task_id and (t := db.get("tasks", task_id)):
        return {"kind": "task", "label": t["title"]}
    if goal_id and (g := db.get("goals", goal_id)):
        return {"kind": "goal", "label": g["title"]}
    if thread_id and (t := db.get("threads", thread_id)):
        return {"kind": "chat", "thread_id": thread_id, "label": t["title"]}
    return {"kind": "run", "label": run_id}


def runs(db, limit: int = 40) -> list[dict]:
    rows = db.all(
        "SELECT run_id, MIN(started) started, MAX(started + ms / 1000.0) ended, MAX(thread_id) thread_id, "
        "MAX(task_id) task_id, MAX(goal_id) goal_id, MAX(step) steps, SUM(kind = 'model') model_calls, "
        "SUM(kind = 'tool') tool_calls, SUM(prompt_tokens + completion_tokens) tokens, "
        "SUM(status = 'error') errors, SUM(status = 'denied') denied, "
        "SUM(json_extract(detail, '$.truncated') = 1) truncated, SUM(json_extract(detail, '$.escalated') = 1) escalations "
        "FROM spans GROUP BY run_id ORDER BY MAX(id) DESC LIMIT ?", (max(1, min(int(limit), 200)),))
    if not rows:
        return rows
    marks = ",".join("?" for _ in rows)
    repeats: dict[str, int] = {}
    for r in db.all(f"SELECT run_id, MAX(n) n FROM (SELECT run_id, sig, COUNT(*) n FROM spans WHERE kind = 'tool' "
                    f"AND sig != '' AND run_id IN ({marks}) GROUP BY run_id, sig) GROUP BY run_id",
                    [r["run_id"] for r in rows]):
        repeats[r["run_id"]] = r["n"]
    for r in rows:
        r["max_repeat"] = repeats.get(r["run_id"], 1)
        r["origin"] = origin(db, r["run_id"], r["thread_id"], r["task_id"], r["goal_id"])
    return rows


def run_detail(db, run_id: str, max_steps: int) -> dict | None:
    spans = db.all("SELECT * FROM spans WHERE run_id = ? ORDER BY started, id", (run_id,))
    if not spans:
        return None
    events = db.all("SELECT id, ts, kind, summary FROM activity WHERE run_id = ? AND kind != 'tool' ORDER BY id",
                    (run_id,))
    counts: dict[str, int] = {}
    last_seen: dict[str, float] = {}
    compacts = [e["ts"] for e in events if e["kind"] == "compact"]
    flags: list[dict] = []
    for s in spans:
        if s["kind"] != "tool" or not s["sig"]:
            continue
        counts[s["sig"]] = counts.get(s["sig"], 0) + 1
        s["repeat"] = counts[s["sig"]]
        if s["repeat"] > 1 and any(last_seen[s["sig"]] <= ts <= s["started"] for ts in compacts):
            s["after_clear"] = True  # called again because compaction cleared the earlier result
        last_seen[s["sig"]] = s["started"]
    for sig, n in counts.items():
        if n > 1:
            first = next(s for s in spans if s["sig"] == sig)
            flags.append({"level": "red" if n >= 3 else "yellow", "kind": "repeat", "sig": sig, "name": first["name"],
                          "n": n, "input": first["input"],
                          "text": f"{first['name']} was called {n} times with the same arguments ({first['input']})"})
    steps = max(s["step"] for s in spans)
    if steps >= max_steps:
        flags.append({"level": "red", "kind": "step_limit", "n": max_steps,
                      "text": f"The run reached the step limit ({max_steps})"})
    for s in spans:
        d = s["detail"] or {}
        if s["kind"] == "model" and d.get("escalated"):
            flags.append({"level": "yellow", "kind": "escalation", "step": s["step"], "reason": d.get("reason") or "",
                          "text": f"Step {s['step']}: handed to the planner "
                          f"({d.get('reason') or 'escalation'})"})
        if s["status"] in ("error", "denied"):
            # Did the run get past it? A later successful call of the same tool means it was retried and worked.
            later = next((x for x in spans if x["kind"] == s["kind"] and x["name"] == s["name"] and x["status"] == "ok"
                          and (x["started"], x["id"]) > (s["started"], s["id"])), None)
            verb = "failed" if s["status"] == "error" else "was refused"
            flags.append({"level": "yellow", "kind": s["status"], "step": s["step"], "name": s["name"],
                          "recovered_step": later["step"] if later else None,
                          "text": f"Step {s['step']}: {s['name']} {verb}"
                          + (f", then worked at step {later['step']}" if later else "")})
        verdict = VERDICT.match(s["output"] or "") if s["kind"] == "model" else None
        if verdict and verdict.group(1) == "REJECT":
            reason = (s["output"] or "")[verdict.end():].strip()[:200]
            check = "acceptance" if d.get("reason") == "acceptance check" else "review"
            flags.append({"level": "yellow", "kind": check, "step": s["step"], "reason": reason,
                          "text": f"Step {s['step']}: the "
                          + ("acceptance check said the goal isn't done" if check == "acceptance"
                             else "result review sent the answer back") + f" ({reason})"})
        if d.get("truncated"):
            later = read_on(spans, s)
            if later:
                s["read_on_step"] = later["step"]
            flags.append({"level": "yellow", "kind": "truncated", "step": s["step"], "name": s["name"],
                          "read_on_step": later["step"] if later else None,
                          "text": f"Step {s['step']}: {s['name']}'s result was cut"
                          + (f", read on at step {later['step']}" if later else "")})
    if s_after := [s for s in spans if s.get("after_clear")]:
        flags.append({"level": "yellow", "kind": "after_clear", "n": len(s_after),
                      "text": f"{len(s_after)} call(s) repeated after compaction cleared their earlier result"})
    curve = [{"id": s["id"], "step": s["step"], "name": s["name"], "prompt": s["prompt_tokens"],
              "cached": s["cached_tokens"], "t": s["started"]} for s in spans if s["kind"] == "model"]
    first = spans[0]
    return {"run_id": run_id, "origin": origin(db, run_id, first["thread_id"], first["task_id"], first["goal_id"]),
            "started": first["started"], "ended": max(s["started"] + s["ms"] / 1000 for s in spans),
            "steps": steps, "max_steps": max_steps, "outcome": outcome(spans, steps >= max_steps),
            "spans": spans, "events": events, "flags": flags, "curve": curve, "compacts": compacts}


_TARGET = re.compile(r'"(url|path)":\s*"([^"]*)')


def read_on(spans: list[dict], cut: dict) -> dict | None:
    """The later call that read on past a cut result: same tool, same url/path, with a start offset. A cut the
    model then read past is the clip doing its job, not trouble (the cut itself was reported to the model)."""
    m = _TARGET.search(cut["input"] or "")
    if not m:
        return None
    return next((x for x in spans if x["kind"] == "tool" and x["name"] == cut["name"]
                 and (x["started"], x["id"]) > (cut["started"], cut["id"]) and '"start"' in (x["input"] or "")
                 and (t := _TARGET.search(x["input"] or "")) and t.group(2) == m.group(2)), None)


def outcome(spans: list[dict], at_limit: bool) -> str:
    """How the run ended, so a problem on the way ("step 1: weather failed") isn't read as the run failing.
    stopped (cancelled), failed (the last model call errored), step_limit, answered, or open (no answer recorded:
    still running, or it ended without one)."""
    if spans[-1]["status"] == "stopped":
        return "stopped"
    models = [s for s in spans if s["kind"] == "model"]
    if models and models[-1]["status"] == "error":
        return "failed"
    if at_limit:
        return "step_limit"
    answered = any(m["status"] == "ok" and (m["output"] or "").strip() and not m["output"].startswith("→")
                   and not VERDICT.match(m["output"]) for m in models)
    return "answered" if answered else "open"


def workflow_trace(db, wid: int) -> dict | None:
    """The DAG with each step's time and tokens, its critical path (the longest chain of durations), and the
    numbers that say whether splitting paid off: parallelism = all step time / critical path, and overhead =
    wall time - critical path (queueing, scheduling and the final review)."""
    wf = db.get("workflows", wid)
    if not wf:
        return None
    nodes = db.all("SELECT * FROM wf_nodes WHERE workflow_id = ? ORDER BY id", (wid,))
    by_id = {n["node_id"]: n for n in nodes}
    for n in nodes:
        done = n["started"] is not None and n["finished"] is not None
        n["seconds"] = (n["finished"] - n["started"]) if done else 0.0
    level: dict[str, int] = {}
    best: dict[str, float] = {}
    prev: dict[str, str | None] = {}

    def walk(nid: str, seen: frozenset = frozenset()) -> None:
        if nid in level or nid in seen:
            return
        deps = [d for d in by_id[nid]["depends_on"] if d in by_id]
        for d in deps:
            walk(d, seen | {nid})
        level[nid] = 1 + max((level.get(d, 0) for d in deps), default=-1)
        top = max(deps, key=lambda d: best.get(d, 0.0), default=None)
        best[nid] = by_id[nid]["seconds"] + (best.get(top, 0.0) if top else 0.0)
        prev[nid] = top

    for n in nodes:
        walk(n["node_id"])
    critical: set[str] = set()
    end = max(best, key=best.get, default=None)
    while end:
        critical.add(end)
        end = prev.get(end)
    path = max(best.values(), default=0.0)
    total = sum(n["seconds"] for n in nodes)
    starts = [n["started"] for n in nodes if n["started"] is not None]
    ends = [n["finished"] for n in nodes if n["finished"] is not None]
    wall = (max(ends) - min(starts)) if starts and ends else 0.0
    has_wall = bool(starts and ends)
    view = [{"node_id": n["node_id"], "task": n["task"], "status": n["status"], "depends_on": n["depends_on"],
             "resources": n["resources"], "seconds": round(n["seconds"], 1), "tokens": n["tokens"],
             "run_id": n["run_id"], "level": level.get(n["node_id"], 0), "critical": n["node_id"] in critical,
             "error": n["error"]} for n in nodes]
    return {"workflow": {"id": wf["id"], "title": wf["title"], "status": wf["status"]}, "nodes": view,
            "metrics": {"steps": len(nodes), "total_seconds": round(total, 1), "critical_seconds": round(path, 1),
                        "wall_seconds": round(wall, 1),
                        "parallelism": round(total / path, 2) if path else None,
                        "overhead_seconds": round(wall - path, 1) if has_wall and path else None,
                        "tokens": sum(n["tokens"] for n in nodes)}}
