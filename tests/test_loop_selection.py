"""The run-loop switch: WISP_LANGGRAPH_LOOP (or pytest --loop) decides which loop background() steps with, and the
conftest fixture puts every test on the selected one without editing it."""
import pytest

from conftest import LOOPS, ScriptedBrain, Stack, _without_loop_id, calls
from wisp.agent import Agent
from wisp.config import Config
from wisp.lc import loop as lc_loop


def test_the_selected_loop_reaches_every_config_a_test_builds(cfg, wise_loop, tmp_path):
    assert wise_loop in LOOPS
    assert cfg.langgraph_loop is (wise_loop == "langgraph")
    assert Config(data_dir=tmp_path).langgraph_loop is (wise_loop == "langgraph")
    assert Config(data_dir=tmp_path, langgraph_loop=False).langgraph_loop is False  # an explicit choice wins


@pytest.mark.parametrize("value,on", [("1", True), ("true", True), ("on", True), ("0", False), ("", False),
                                      ("no", False)])
def test_the_flag_is_read_when_the_config_is_built(monkeypatch, tmp_path, value, on):
    monkeypatch.setenv("WISP_LANGGRAPH_LOOP", value)
    assert Config(data_dir=tmp_path).langgraph_loop is on


async def test_background_steps_with_the_loop_the_flag_names(cfg, wise_loop, monkeypatch):
    used = []
    native, graph = Agent._native_loop, lc_loop.run_loop

    async def spy_native(self, *a, **k):
        used.append("legacy")
        return await native(self, *a, **k)

    async def spy_graph(*a, **k):
        used.append("langgraph")
        return await graph(*a, **k)
    monkeypatch.setattr(Agent, "_native_loop", spy_native)
    monkeypatch.setattr(lc_loop, "run_loop", spy_graph)
    s = Stack(cfg, ScriptedBrain([calls(("todo_list", {}))]))
    final, ctx = await s.agent.background("look at my to-dos")
    assert used == [wise_loop]
    assert (final, ctx.steps) == ("done", 2)


def test_ledger_ids_drop_only_the_loop_id():
    assert _without_loop_id("tests/t.py::test_a[langgraph]") == "tests/t.py::test_a"
    assert _without_loop_id("tests/t.py::test_a[x-1-langgraph]") == "tests/t.py::test_a[x-1]"
    assert _without_loop_id("tests/t.py::test_a[langgraph-x]") == "tests/t.py::test_a[x]"
    assert _without_loop_id("tests/t.py::test_a") == "tests/t.py::test_a"
