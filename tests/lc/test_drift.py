"""Anti-drift: wisp/lc may run Wise's logic only by calling the same Agent methods the legacy loop calls, never by
copying it. Read from the source (AST), so a new call shows up here before it can make the two loops differ:

- what wisp/lc touches on the agent and its pipeline is an allow-list (spec §2.9 point 5);
- Agent._native_loop still calls exactly the set the LangGraph loop mirrors: a stage added to one loop and not the
  other fails here, and the fix is to add it to both (and to this list);
- wisp/lc never imports a stage module (wisp.middleware.*): stages run inside pipeline calls, not from the graph;
- the one piece the LangGraph loop has to restate, the step cap (WiseLoop.abefore_model), reads and writes exactly the
  RunContext fields Agent._native_loop does, and both raise the same STEP_LIMIT string (imported, not copied).
"""
import ast
from pathlib import Path

import pytest

import wisp

pytestmark = pytest.mark.parametrize("wise_loop", ["langgraph"], indirect=True)  # reads source: runs once

WISP = Path(wisp.__file__).parent
LC = sorted((WISP / "lc").glob("*.py"))

# What the legacy loop and the LangGraph loop both call: the loop's whole contract with the agent.
LOOP_CALLS = {"cfg.max_steps", "routed", "_step", "execute_tool", "hooks.emit",
              "pipeline.before_step", "pipeline.tail_notes", "pipeline.after_tools"}
# Only wisp/lc needs these: the brain (the graph's model; the brain each call uses comes from _step), the tool names
# (the graph's tool node) and its own graph cache on the agent.
LC_ONLY = {"brain", "tools", "_lc_graphs"}
# From wisp.agent, wisp/lc imports only the innermost model call, the legacy loop's assistant-message builder and the
# step-limit error text.
AGENT_IMPORTS = {"_complete", "tool_call_message", "STEP_LIMIT"}
NESTED = {"cfg", "hooks", "pipeline"}  # attributes read one level further (agent.pipeline.after_tools)


def _is_agent(node, aliases: set[str]) -> bool:
    """`agent`, `self` in the agent's own methods, `<x>.agent` (LoopRun.agent), or a local bound to one of them."""
    return (isinstance(node, ast.Name) and node.id in aliases) or (isinstance(node, ast.Attribute)
                                                                   and node.attr == "agent")


def _is_ctx(node, aliases: set[str]) -> bool:
    """`ctx`, `<x>.ctx` (LoopRun.ctx), or a local bound to one of them."""
    return (isinstance(node, ast.Name) and node.id in aliases) or (isinstance(node, ast.Attribute)
                                                                   and node.attr == "ctx")


def _aliases(tree, roots: set[str], match=_is_agent) -> set[str]:
    """Names assigned from an agent expression (`a = r.agent`, `a, ctx = r.agent, r.ctx`), to a fixed point."""
    names = set(roots)
    while True:
        before = len(names)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Assign):
                continue
            for target in node.targets:
                pairs = zip(target.elts, node.value.elts) if isinstance(target, ast.Tuple) \
                    and isinstance(node.value, ast.Tuple) else [(target, node.value)]
                names |= {t.id for t, v in pairs if isinstance(t, ast.Name) and match(v, names)}
        if len(names) == before:
            return names


def agent_uses(tree, roots=frozenset({"agent"})) -> set[str]:
    """Every attribute read on the agent ("execute_tool", "pipeline.after_tools", "getattr" targets included)."""
    aliases = _aliases(tree, set(roots))
    uses = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            if _is_agent(node.value, aliases) and node.attr not in NESTED:
                uses.add(node.attr)
            elif isinstance(node.value, ast.Attribute) and node.value.attr in NESTED \
                    and _is_agent(node.value.value, aliases):
                uses.add(f"{node.value.attr}.{node.attr}")
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) \
                and node.func.id in ("getattr", "setattr", "hasattr") and len(node.args) >= 2 \
                and _is_agent(node.args[0], aliases) and isinstance(node.args[1], ast.Constant):
            uses.add(node.args[1].value)
    return uses


def ctx_uses(tree) -> set[tuple[str, str]]:
    """(field, "read" | "write") for every RunContext field read or assigned (`ctx.steps += 1` is both)."""
    aliases = _aliases(tree, {"ctx"}, _is_ctx)
    uses = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and _is_ctx(node.value, aliases):
            uses.add((node.attr, "write" if isinstance(node.ctx, ast.Store) else "read"))
        if isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Attribute) \
                and _is_ctx(node.target.value, aliases):
            uses.add((node.target.attr, "read"))
    return uses


def imports(src: str) -> list[tuple[str, str]]:
    """(absolute module, name) for every import in the source of a wisp/lc module."""
    out = []
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.Import):
            out += [(a.name, "") for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = ".".join(["wisp", "lc"][:2 - node.level + 1]) if node.level else ""
            module = ".".join(p for p in (base, node.module or "") if p)
            for a in node.names:  # `from .. import middleware` imports a module too
                out.append((module, a.name))
                out.append((f"{module}.{a.name}", ""))
    return out


def native_loop() -> ast.AsyncFunctionDef:
    tree = ast.parse((WISP / "agent.py").read_text(encoding="utf-8"))
    return next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == "_native_loop")


def test_the_legacy_loop_calls_exactly_what_the_langgraph_loop_mirrors():
    assert agent_uses(native_loop(), roots={"self"}) == LOOP_CALLS


def test_wisp_lc_touches_only_the_allowed_agent_and_pipeline_attributes():
    used = {}
    for path in LC:
        for use in agent_uses(ast.parse(path.read_text(encoding="utf-8"))):
            used.setdefault(use, []).append(path.name)
    extra = {u: files for u, files in used.items() if u not in LOOP_CALLS | LC_ONLY}
    assert not extra, f"wisp/lc reaches into the agent beyond the loop's contract: {extra}"
    # Every loop call is made from wisp/lc: one missing means the LangGraph loop skips a stage the legacy one runs.
    assert LOOP_CALLS <= set(used), f"wisp/lc never calls {sorted(LOOP_CALLS - set(used))}"


def test_wisp_lc_imports_no_stage_and_only_two_names_from_the_agent():
    for path in LC:
        for module, name in imports(path.read_text(encoding="utf-8")):
            assert not (module == "wisp.middleware" or module.startswith("wisp.middleware.")), \
                f"{path.name} imports the stage module {module}: stages run inside pipeline calls"
            if module == "wisp.agent" and name:
                assert name in AGENT_IMPORTS, f"{path.name} imports {name} from wisp.agent"


def test_the_step_cap_touches_the_same_run_context_fields_on_both_loops():
    """The cap is restated in WiseLoop (LangGraph has no loop body to call): a ctx write added to one copy only, or
    a field one copy reads and the other doesn't, fails here before it can make the loops differ."""
    legacy = ctx_uses(native_loop())
    lc = set()
    for path in LC:
        lc |= ctx_uses(ast.parse(path.read_text(encoding="utf-8")))
    assert legacy == lc
    assert ("steps", "write") in legacy and ("cap_escalated", "write") in legacy  # the walker found the cap


def test_both_loops_raise_the_one_step_limit_string():
    """No copy of the text: Agent and wisp/lc both use agent.STEP_LIMIT."""
    from wisp.agent import STEP_LIMIT
    for path in [WISP / "agent.py", *LC]:
        assert STEP_LIMIT not in path.read_text(encoding="utf-8").replace(f'STEP_LIMIT = "{STEP_LIMIT}"', ""), \
            f"{path.name} spells out the step-limit message instead of using STEP_LIMIT"


def test_the_checker_sees_aliases_getattr_and_stage_imports():
    """The checks above are only as good as what the walker finds: it must see through the forms wisp/lc uses."""
    src = ("def f(r, agent):\n"
           "    a, ctx = r.agent, r.ctx\n"
           "    b = a\n"
           "    b.pipeline.compact(ctx)\n"
           "    r.agent.hooks.emit_async('x')\n"
           "    getattr(agent, 'db', None)\n"
           "    ctx.pipeline.ignored()\n")
    assert agent_uses(ast.parse(src)) == {"pipeline.compact", "hooks.emit_async", "db"}
    src = ("def g(r):\n"
           "    a, c = r.agent, r.ctx\n"
           "    if c.workflow: c.escalate = 'x'\n"
           "    r.ctx.steps += 1\n"
           "    a.ctx_like = 1\n")
    assert ctx_uses(ast.parse(src)) == {("workflow", "read"), ("escalate", "write"), ("steps", "read"),
                                        ("steps", "write")}
    found = imports("from ..middleware import budget\nfrom ..middleware.loops import X\nfrom .middleware import W\n")
    assert ("wisp.middleware.budget", "") in found and ("wisp.middleware.loops", "X") in found
    assert ("wisp.lc.middleware", "W") in found
