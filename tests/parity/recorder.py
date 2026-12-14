"""TraceRecorder: everything a background run does that another run loop must do the same way.

The LangGraph migration (wisp/lc) has to keep Agent.background() byte-for-byte: the same messages and tool schemas
reach the brain, the same tools run in the same order with the same results, and the run leaves the same rows and
RunContext behind. The recorder wraps the seams both loops go through (the brains' `complete`,
`pipeline.call_model`, `agent.execute_tool`, `agent.background`, hook emits, and the step stages before_step,
tail_notes, after_step and after_tools) and reads the rows a run writes, so a scenario recorded on the legacy loop
can be compared, as JSON text (key order included), with the same scenario on another loop. The stages are recorded
because most of them leave no other trace in a scenario (after_tools does nothing without Plan-and-Execute): a loop
that skipped one, say after_tools for the batch the step cap ends on, would otherwise pass.

Only what is not deterministic is normalised: run ids, generated tool-call ids, uuids and the test's temporary
directory. Timestamps and durations are left out. Long strings (the system prompt, big tool results) are stored
once under `texts` and referenced by a short hash, so a golden stays readable."""
from __future__ import annotations

import copy
import hashlib
import json
import re
from pathlib import Path

# Rows a run writes, and the columns compared (ids, timestamps and durations are left out).
TABLES = {
    "brain_usage": ("run_id", "thread_id", "task_id", "goal_id", "step", "role", "brain", "prompt_tokens",
                    "completion_tokens", "escalated", "reason", "cached_tokens"),
    "activity": ("run_id", "kind", "summary"),
    "spans": ("run_id", "step", "kind", "name", "status", "sig"),
    "messages": ("thread_id", "role", "kind", "content", "meta"),
    "approvals": ("run_id", "connector", "method", "action_class", "target", "purpose", "status"),
    "side_effects": ("key", "workflow_id", "node_id", "tool", "result", "status"),
}
# RunContext fields that describe how a run went.
CTX_FIELDS = ("steps", "tokens", "problems", "call_sigs", "cap_escalated", "escalate", "cleared", "refs", "tainted",
              "untrusted_seen", "promoted", "effect_counts", "loop_stop")
INTERN_AT = 400  # strings this long go to `texts`
ROLES = {"system": "s", "user": "u", "assistant": "a", "tool": "t"}
CALL_ID = re.compile(r"call_[0-9a-f]{10}")
UUID = re.compile(r"\b[0-9a-f]{8}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{12}\b")


def _reply(r) -> dict:
    return {"content": r.content, "reasoning": r.reasoning, "finish_reason": r.finish_reason,
            "tool_calls": [{"id": c.id, "name": c.name, "arguments": copy.deepcopy(c.arguments)}
                           for c in r.tool_calls],
            "usage": dict(r.usage or {}), "cached_tokens": r.cached_tokens}


def _roles(messages) -> str:
    """The messages a stage saw, as one letter per role ("ssuat"): which batch it ran after, not the text (the
    brain events have that, and the tmp path in some contents would make a cut-off prefix differ)."""
    return "".join(ROLES.get(m.get("role"), "?") for m in messages)


def _jsonable(value):
    """Plain JSON data; sets are sorted (their order is not part of the behaviour)."""
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, (set, frozenset)):
        return sorted(_jsonable(v) for v in value)
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    return repr(value)


class TraceRecorder:
    """Install on a Stack before the run; `snapshot()` afterwards gives the JSON-able trace."""

    def __init__(self, stack, tmp_path: Path):
        self.stack, self.agent, self.db = stack, stack.agent, stack.db
        self.tmp = Path(tmp_path)
        self.events: list[dict] = []
        self.runs: list[dict] = []
        self._ctxs: list = []
        # Only rows written from now on are compared (the seed data is the same everywhere).
        self.baseline = {t: (self.db.one(f"SELECT MAX(id) AS n FROM {t}") or {}).get("n") or 0 for t in TABLES}
        self._wrap_brains()
        self._wrap_agent()

    # -- seams ------------------------------------------------------------------------------------------------
    def _wrap_brains(self) -> None:
        brain = self.agent.brain
        leaves = [brain]
        for attr in ("planner", "executor"):  # RoutedBrain: the tiers are what actually get called
            if getattr(brain, attr, None) is not None and getattr(brain, attr) not in leaves:
                leaves.append(getattr(brain, attr))
        for b in leaves:
            self._wrap_complete(b)

    def _wrap_complete(self, brain) -> None:
        orig, events = brain.complete, self.events
        label = getattr(brain, "label", None) or getattr(brain, "name", "brain")

        async def complete(messages, tools):
            ev = {"ev": "brain", "brain": label, "messages": copy.deepcopy(messages),
                  "tools": ",".join(t["function"]["name"] for t in tools),
                  "tools_sha": hashlib.sha256(json.dumps(tools, ensure_ascii=False, default=str)
                                              .encode()).hexdigest()[:16]}
            events.append(ev)
            try:
                reply = await orig(messages, tools)
            except BaseException as e:
                ev["raised"] = type(e).__name__
                raise
            ev["reply"] = _reply(reply)
            return reply
        brain.complete = complete

    def _wrap_agent(self) -> None:
        agent, events, runs, ctxs = self.agent, self.events, self.runs, self._ctxs
        call_model = agent.pipeline.call_model

        async def traced_call_model(call, innermost):
            events.append({"ev": "model", "role": call.role, "reason": call.reason, "escalated": call.escalated})
            return await call_model(call, innermost)
        agent.pipeline.call_model = traced_call_model

        self._wrap_stages()

        execute_tool = agent.execute_tool

        async def traced_execute_tool(ctx, name, args, approval_thread):
            ev = {"ev": "tool", "name": name, "args": copy.deepcopy(args), "approval_thread": approval_thread}
            events.append(ev)
            try:
                result = await execute_tool(ctx, name, args, approval_thread)
            except BaseException as e:
                ev["raised"] = type(e).__name__
                raise
            ev["result"] = result
            return result
        agent.execute_tool = traced_execute_tool

        emit, emit_async = agent.hooks.emit, agent.hooks.emit_async

        def traced_emit(event, **payload):
            events.append({"ev": "hook", "event": event, "name": payload.get("name")})
            return emit(event, **payload)

        def traced_emit_async(event, **payload):
            events.append({"ev": "hook_async", "event": event})
            return emit_async(event, **payload)
        agent.hooks.emit, agent.hooks.emit_async = traced_emit, traced_emit_async

        background = agent.background

        async def traced_background(instruction, *args, on_ctx=None, **kw):
            run = {"instruction": instruction, "goal_id": kw.get("goal_id"), "task_id": kw.get("task_id")}
            runs.append(run)
            events.append({"ev": "run", "instruction": instruction})

            def capture(ctx):
                run["ctx"] = ctx
                ctxs.append(ctx)
                if on_ctx:
                    on_ctx(ctx)
            try:
                final, ctx = await background(instruction, *args, on_ctx=capture, **kw)
            except BaseException as e:
                run["error"] = {"type": type(e).__name__, "message": str(e)[:300]}
                raise
            run["final"] = final
            return final, ctx
        agent.background = traced_background

    def _wrap_stages(self) -> None:
        """before_step, tail_notes, after_step and after_tools: when each runs, at which ctx.steps, on which messages."""
        pipe, events = self.agent.pipeline, self.events
        before_step, tail_notes, after_step, after_tools = (pipe.before_step, pipe.tail_notes, pipe.after_step,
                                                            pipe.after_tools)

        def stage(name, ctx, messages=None, **extra):
            ev = {"ev": "stage", "stage": name, "steps": ctx.steps}
            if messages is not None:
                ev["messages"] = _roles(messages)
            events.append({**ev, **extra})

        def traced_before_step(ctx, messages):
            stage("before_step", ctx, messages)
            return before_step(ctx, messages)

        def traced_tail_notes(ctx):
            notes = tail_notes(ctx)
            stage("tail_notes", ctx, notes=len(notes))
            return notes

        async def traced_after_step(ctx, messages, reply):
            stage("after_step", ctx, messages, calls=[c.name for c in reply.tool_calls])
            return await after_step(ctx, messages, reply)

        async def traced_after_tools(ctx, messages):
            stage("after_tools", ctx, messages)
            return await after_tools(ctx, messages)
        pipe.before_step, pipe.tail_notes = traced_before_step, traced_tail_notes
        pipe.after_step, pipe.after_tools = traced_after_step, traced_after_tools

    # -- result -----------------------------------------------------------------------------------------------
    def _rows(self) -> dict:
        out = {}
        for table, cols in TABLES.items():
            rows = self.db.all(f"SELECT {', '.join(cols)} FROM {table} WHERE id > ? ORDER BY id",
                               (self.baseline[table],))
            out[table] = [[r[c] for c in cols] for r in rows]
        return out

    def _ctx(self, ctx) -> dict:
        return {f: _jsonable(getattr(ctx, f)) for f in CTX_FIELDS}

    def snapshot(self) -> dict:
        runs = []
        for r in self.runs:
            ctx = r.get("ctx")
            runs.append({"instruction": r["instruction"], "goal_id": r["goal_id"], "task_id": r["task_id"],
                         "final": r.get("final"), "error": r.get("error"),
                         "ctx": self._ctx(ctx) if ctx is not None else None})
        raw = {"events": _jsonable(self.events), "runs": runs, "rows": _jsonable(self._rows())}
        return Normaliser(self.tmp, [c.run_id for c in self._ctxs]).apply(raw)


class Normaliser:
    """Stable names for what differs between two runs of the same scenario, then long strings interned."""

    def __init__(self, tmp: Path, run_ids: list[str]):
        paths = {str(tmp), str(tmp.resolve()), tmp.as_posix(), tmp.resolve().as_posix()}
        # Also as they appear inside JSON text (tool arguments are json.dumps'ed into the history).
        paths |= {p.replace("\\", "\\\\") for p in paths}
        self.paths = sorted(paths, key=len, reverse=True)
        self.run_ids = {}
        for rid in run_ids:
            self.run_ids.setdefault(rid, f"<run{len(self.run_ids) + 1}>")
        self.ids: dict[str, str] = {}
        self.counts: dict[str, int] = {}
        self.texts: dict[str, str] = {}

    def _sub(self, pattern: re.Pattern, prefix: str, s: str) -> str:
        def repl(m):
            if m.group(0) not in self.ids:
                self.counts[prefix] = self.counts.get(prefix, 0) + 1
                self.ids[m.group(0)] = f"<{prefix}{self.counts[prefix]}>"
            return self.ids[m.group(0)]
        return pattern.sub(repl, s)

    def text(self, s: str) -> str:
        for p in self.paths:
            s = s.replace(p, "<tmp>")
        for rid, name in self.run_ids.items():
            s = s.replace(rid, name)
        s = self._sub(CALL_ID, "call", s)
        return self._sub(UUID, "uuid", s)

    def norm(self, v):
        if isinstance(v, dict):
            return {self.text(k): self.norm(x) for k, x in v.items()}
        if isinstance(v, list):
            return [self.norm(x) for x in v]
        if isinstance(v, str):
            return self.text(v)
        return v

    def intern(self, v):
        if isinstance(v, dict):
            return {k: self.intern(x) for k, x in v.items()}
        if isinstance(v, list):
            return [self.intern(x) for x in v]
        if isinstance(v, str) and len(v) >= INTERN_AT:
            key = "@" + hashlib.sha256(v.encode("utf-8")).hexdigest()[:12]
            self.texts.setdefault(key, v)
            return key
        return v

    def apply(self, raw: dict) -> dict:
        body = self.intern(self.norm(raw))
        return {**body, "texts": self.texts}


def dumps(snapshot: dict) -> str:
    """The golden file's text: key order is part of what is compared."""
    return json.dumps(snapshot, ensure_ascii=False, indent=1) + "\n"
