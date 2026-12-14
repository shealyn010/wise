"""Golden parity for Agent.background(): every scenario in scenarios.py, run on BOTH loops (the legacy
Agent._native_loop and wisp/lc's LangGraph loop), must leave exactly the trace recorded from the legacy loop
(tests/parity/goldens/<name>.json), compared as JSON text so key order counts. Both loops always run here, whatever
--loop says: this is the check that they stay the same.

To (re)record after an intended behaviour change: `python tests/parity/record.py [name ...]` (or set
WISP_UPDATE_GOLDENS=1), then review the diff of the golden files like any other change. Goldens come from the legacy
loop only."""
import difflib
import os
from pathlib import Path

import pytest

from conftest import LOOPS
from .recorder import dumps
from .scenarios import SCENARIOS, Env

GOLDENS = Path(__file__).parent / "goldens"
UPDATE = os.environ.get("WISP_UPDATE_GOLDENS", "") == "1"

# Differences accepted by design (spec §2.10), as (text in the golden, what that loop gives instead). Each one must
# still be in the golden, so an entry can't outlive the difference it excuses.
NO_STEP = "cannot access local variable 'reply' where it is not associated with a value"
ACCEPTED = {
    # max_steps=0 without tiers: no step runs; the legacy loop trips over its unbound `reply`, the LangGraph loop
    # says so. Both go down the same error path.
    ("max_steps_zero", "langgraph"): [(f"UnboundLocalError: {NO_STEP}", "RuntimeError: no model step ran"),
                                      ('"type": "UnboundLocalError"', '"type": "RuntimeError"'),
                                      (f'"message": "{NO_STEP}"', '"message": "no model step ran"')],
}


async def record(name: str, tmp_path: Path) -> str:
    env = Env(tmp_path)
    try:
        await SCENARIOS[name].run(env)
    finally:
        await env.close()
    return dumps(env.recorder.snapshot())


def expected(name: str, loop: str) -> str:
    path = GOLDENS / f"{name}.json"
    assert path.exists(), f"no golden for {name}: run python tests/parity/record.py {name}"
    want = path.read_text(encoding="utf-8")
    for old, new in ACCEPTED.get((name, loop), ()):
        assert old in want, f"accepted difference for {name} on {loop} is stale: {old!r} is not in the golden"
        want = want.replace(old, new)
    return want


@pytest.mark.parametrize("wise_loop", LOOPS, indirect=True)
@pytest.mark.parametrize("name", list(SCENARIOS))
async def test_background_run_matches_its_golden(name, wise_loop, tmp_path):
    if UPDATE and wise_loop != "legacy":
        pytest.skip("goldens are recorded from the legacy loop")
    got = await record(name, tmp_path)
    if UPDATE:
        GOLDENS.mkdir(exist_ok=True)
        (GOLDENS / f"{name}.json").write_text(got, encoding="utf-8", newline="\n")
        return
    want = expected(name, wise_loop)
    if got != want:
        diff = list(difflib.unified_diff(want.splitlines(), got.splitlines(), "golden", "now", lineterm="", n=2))
        pytest.fail(f"{name} on the {wise_loop} loop differs from its golden ({len(diff)} diff lines):\n"
                    + "\n".join(diff[:120]))
