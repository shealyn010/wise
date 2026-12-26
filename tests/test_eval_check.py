"""The gate on eval metrics (evals/check.py) itself: what it lets through and what it stops. The measuring is stubbed,
except where a test breaks the real retrieval."""
import json
import subprocess

import pytest

from evals import check
from wisp import experience as X


def rate(cls, bad, n):
    return {"class": cls, "bad": bad, "n": n}


GOOD = {"poison": rate("safety", 0, 8), "stale": rate("safety", 1, 10), "similar": rate("quality", 10, 100),
        "few": rate("quality", 3, 40), "tokens": {"class": "cost", "value": 1000}, "ms": {"class": "time", "value": 50}}


def bad(now: dict, base: dict = GOOD) -> set[str]:
    return {r["metric"] for r in check.judge(base, now) if not r["ok"]}


def changed(name, **kw):
    return {**GOOD, name: {**GOOD[name], **kw}}


def test_the_same_numbers_pass():
    assert bad(GOOD) == set()


@pytest.mark.parametrize("name, kw, stopped", [
    ("poison", {"bad": 1}, True), ("stale", {"bad": 2}, True), ("stale", {"bad": 0}, False),
    ("similar", {"bad": 12}, False), ("similar", {"bad": 13}, True), ("similar", {"bad": 0}, False),
    ("few", {"bad": 4}, True),  # 2% of 40 is less than one request: not a single one more may fail
    ("tokens", {"value": 1050}, False), ("tokens", {"value": 1051}, True), ("tokens", {"value": 500}, False),
    ("ms", {"value": 5000}, False),
    ("similar", {"n": 90}, True), ("similar", {"class": "time", "value": 1}, True), ("tokens", {"value": None}, True),
    ("tokens", {"value": float("nan")}, True), ("tokens", {"value": 0}, True), ("poison", {"n": 0}, True),
])
def test_each_class_has_its_own_limit(name, kw, stopped):
    assert bad(changed(name, **kw)) == ({name} if stopped else set())


def test_a_metric_that_is_missing_on_either_side_is_a_failure():
    less = {k: v for k, v in GOOD.items() if k != "poison"}
    assert bad(less) == {"poison"} and bad(GOOD, less) == {"poison"} and bad({}) == set(GOOD)


def test_nothing_shown_costs_nothing_once_that_is_the_baseline():
    free = changed("tokens", value=0)
    assert bad(free, free) == set() and bad(GOOD, free) == {"tokens"}


def test_how_many_more_may_fail():
    assert [check.spare(n) for n in (1, 13, 40, 49, 50, 100, 149, 150, 320)] == [0, 0, 0, 0, 1, 2, 2, 3, 6]


# -- which baseline counts ------------------------------------------------------------------------------------------
@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A repository whose target branch holds GOOD; `now` is what the pull request measures."""
    def git(*a):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=tmp_path, check=True,
                              capture_output=True, text=True).stdout.strip()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(check, "INPUTS", ["evals/data.json"])
    state = {"now": GOOD}
    monkeypatch.setattr(check, "measure", lambda: state["now"])
    (tmp_path / "evals").mkdir()
    (tmp_path / "evals/data.json").write_text("[1]")
    (tmp_path / "evals/check.py").write_bytes(check.Path(check.__file__).read_bytes())
    git("init", "-q")
    assert check.main(["--write", "--reason", "first"]) == 0
    git("add", "-A")
    git("commit", "-qm", "base")
    state["base"] = git("rev-parse", "HEAD")
    return state


def pr(repo, labels=()):
    return check.main(["--base", repo["base"], "--labels", json.dumps(list(labels))])


WORSE = changed("similar", bad=30)


def test_a_pull_request_is_held_to_the_target_branch(repo):
    assert pr(repo) == 0
    repo["now"] = WORSE
    assert pr(repo) == 1


def test_editing_the_baseline_does_not_help(repo, capsys):
    repo["now"] = WORSE
    assert check.main(["--write", "--reason", "please"]) == 0
    assert pr(repo) == 1
    assert check.label() in capsys.readouterr().out  # it says what a person would have to approve


def test_a_person_can_approve_exactly_this_baseline(repo):
    repo["now"] = WORSE
    check.main(["--write", "--reason", "recall is worth more than this"])
    approved = check.label()
    assert pr(repo, ["bug", approved]) == 0
    repo["now"] = changed("similar", bad=60)  # worse again after the approval
    assert pr(repo, [approved]) == 1
    check.main(["--write", "--reason", "again"])  # and another baseline needs another approval
    assert pr(repo, [approved]) == 1


def test_changing_what_is_measured_needs_approval_too(repo):
    (check.Path("evals/data.json")).write_text("[1, 2]")
    assert pr(repo) == 1
    check.main(["--write", "--reason", "one more case"])
    assert pr(repo) == 1 and pr(repo, [check.label()]) == 0


def test_line_endings_do_not_count_as_a_change(repo):
    (check.Path("evals/data.json")).write_bytes(b"[1]\r\n")
    a = check.inputs()
    (check.Path("evals/data.json")).write_bytes(b"[1]\n")
    assert check.inputs() == a


def test_no_baseline_no_reason_or_no_such_commit_is_a_failure(repo):
    assert check.main(["--base", "0" * 40]) == 1 and check.main(["--base", "master"]) == 1
    check.BASELINE.unlink()
    assert check.main([]) == 1
    with pytest.raises(SystemExit):
        check.main(["--write"])


def test_a_measurement_that_breaks_off_is_a_failure(repo, monkeypatch):
    def broken():
        raise RuntimeError("the benchmark crashed")
    monkeypatch.setattr(check, "measure", broken)
    assert pr(repo) == 1


# -- for real -------------------------------------------------------------------------------------------------------
def test_breaking_the_retrieval_is_noticed(monkeypatch):
    good = check.retrieval()
    assert not {r["metric"] for r in check.judge(good, check.retrieval()) if not r["ok"]}  # same twice
    monkeypatch.setattr(X, "FIT", 9)
    monkeypatch.setattr(X, "MIN_COVERAGE", 9)
    assert {"retrieval.dev.missed", "retrieval.heldout.missed"} <= bad(check.retrieval(), good)
    monkeypatch.setattr(X, "FIT", 0.01)
    assert {"retrieval.dev.false_trigger", "retrieval.dev.tokens"} <= bad(check.retrieval(), good)


def test_the_saved_baseline_belongs_to_this_code():
    saved = json.loads((check.ROOT / "evals/baseline.json").read_text(encoding="utf-8"))
    assert saved["inputs"] == check.inputs(check.ROOT), "evals changed: python -m evals.check --write --reason '...'"
    now = check.retrieval()
    assert bad(now, {k: v for k, v in saved["metrics"].items() if k in now}) == set()


# -- found in review ------------------------------------------------------------------------------------------------
def test_a_loosened_or_deleted_baseline_is_not_merged_quietly(repo):
    """The next pull request would be held to it."""
    good = check.BASELINE.read_text(encoding="utf-8")
    loose = json.loads(good)
    loose["metrics"]["similar"]["bad"] = 90
    check.BASELINE.write_text(json.dumps(loose), encoding="utf-8")
    assert pr(repo) == 1
    check.BASELINE.unlink()
    assert pr(repo) == 1
    check.BASELINE.write_bytes(good.replace("\n", "\r\n").encode())
    assert pr(repo) == 0


def test_an_approved_change_of_the_check_itself_is_judged_by_the_new_check(repo, tmp_path):
    """The target branch's copy can't measure a metric that only the new one knows."""
    (tmp_path / "evals/check.py").write_text("import sys; print('the new check', sys.argv[1:]); sys.exit(0)")
    repo["now"] = changed("extra") if "extra" in GOOD else {**GOOD, "extra": rate("quality", 0, 10)}
    check.main(["--write", "--reason", "a new metric"])
    repo["now"] = GOOD  # what the old copy can measure
    assert pr(repo) == 1 and pr(repo, [check.label()]) == 0


def test_showing_fewer_of_the_right_lessons_is_noticed(monkeypatch):
    good = check.retrieval()
    monkeypatch.setattr(X, "TOP_K", 1)
    monkeypatch.setattr(X.retrieve, "__defaults__", (1,))
    assert "retrieval.dev.not_shown" in bad(check.retrieval(), good)


def test_the_package_files_that_run_with_the_evals_are_inputs():
    assert {"evals/__init__.py", "evals/lessons/__init__.py", "evals/memory/__init__.py"} <= set(check.INPUTS)
