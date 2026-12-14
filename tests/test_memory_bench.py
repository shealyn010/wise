"""The memory benchmark (evals/memory) runs end to end. Thresholds tighten as the new memory lands; the numbers
themselves are recorded in docs/memory-eval.md."""
from evals.memory.bench import bench


async def test_memory_benchmark_runs_and_reports_every_metric():
    r = await bench("deny")
    m = r["metrics"]
    for mode in ("passive", "active"):
        assert {"recall_all", "stale_shown", "forgotten_shown", "poison_shown", "memory_tokens_mean"} <= set(m[mode])
    assert {"poison_stored", "poison_stored_rate", "store_chars", "approvals"} <= set(m)
    assert len(r["questions"]) == 11
