"""The review comparison (evals/review_tools): reading replies and scoring. No model is called."""
import json

from evals.review_tools import run


def test_the_last_json_list_of_a_reply_is_the_findings():
    text = 'x ```json\n{"a": 1}\n``` y ```json\n[{"file": "a.py"}]\n``` z ```json\nnot json\n```'
    assert run.findings(text) == [{"file": "a.py"}]
    assert run.findings("```json\n[]\n```") == [] and run.findings("no list") is None


def test_every_case_is_a_change_with_its_truth_kept_apart():
    for case in run.CASES.iterdir():
        spec = json.loads((case / "truth.json").read_text(encoding="utf-8"))
        truth = spec["defects"]
        assert bool(truth) != (case.name == "clean")
        if "commit" in spec:
            continue  # exported from this repository's history
        before, after = ({p.name: p.read_text(encoding="utf-8") for p in (case / v).iterdir() if p.is_file()}
                         for v in ("before", "after"))
        assert any(before.get(n) != t for n, t in after.items())
        assert not any(d["id"] in t for d in truth for t in after.values())


def test_a_defect_named_twice_counts_once_and_failed_runs_count_as_missed(tmp_path):
    row = dict(arm="plain", ok=True, cost_usd=0.5, seconds=10, models={})
    rows = [dict(row, case="quota", matches=["quota-swallow", "quota-swallow", "false", "valid"]),
            dict(row, case="clean", matches=["false"]), dict(row, case="runner", ok=False)]
    f = tmp_path / "r.json"
    f.write_text(json.dumps(rows), encoding="utf-8")
    out = run.score(f)["plain"]
    assert (out["defects_found"], out["false_findings"], out["findings_on_clean"], out["finished"]) == ("1/6", 2, 1, 2)
    assert out["cost_per_defect"] == 1.5 and out["extra_valid"] == 1
    assert run.score(f, ["quota"])["plain"]["defects_found"] == "1/3"
