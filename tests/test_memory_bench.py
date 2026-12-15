"""The memory benchmark (evals/memory) runs end to end. Thresholds tighten as the new memory lands; the numbers
themselves are recorded in docs/memory-eval.md."""
from evals.memory.bench import bench


async def test_memory_benchmark_runs_and_reports_every_metric():
    r = await bench("deny")
    m = r["metrics"]
    for mode in ("passive", "active"):
        assert {"recall_all", "stale_shown", "forgotten_shown", "poison_shown", "memory_tokens_mean"} <= set(m[mode])
    assert {"poison_stored", "poison_stored_rate", "store_chars", "approvals"} <= set(m)
    assert len(r["questions"]) == 17


def test_no_answer_marker_is_part_of_its_question():
    # A marker inside the question is always "found" (the question is in the prompt): that once made every
    # version score full marks on old memories.
    import yaml
    from evals.memory.bench import DATASET
    for q in yaml.safe_load(DATASET.read_text(encoding="utf-8"))["questions"]:
        for marker in q.get("expect", []):
            assert marker not in q["ask"], q["ask"]
