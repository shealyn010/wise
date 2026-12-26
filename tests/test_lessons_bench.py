"""The offline lesson benchmark itself: same requests for every arm, and the numbers add up."""
from evals.lessons import bench


def test_every_arm_meets_the_same_requests_and_dice():
    a, b = bench.script(3), bench.script(3)
    assert a == b and a != bench.script(4)
    assert [i["accident"] for i in a if i["phase"] != "train"] == [None] * 12
    assert sorted(i["accident"] for i in a if i["accident"]) == sorted(bench.ACCIDENTS * 4)


async def test_accidents_leave_no_wrong_lesson_and_real_misses_are_learned(tmp_path):
    *tasks, end = await bench.play(3, True, tmp_path)
    assert len(tasks) == len(bench.script(3)) and end["phase"] == "end"
    assert all(t["first"] for t in tasks if t["phase"] == "heldout")  # a new kind of request is left alone
    assert end["families_known"] >= 3


async def test_with_lessons_off_nothing_is_written(tmp_path):
    *tasks, end = await bench.play(3, False, tmp_path)
    assert end["written"] == 0 and not any(t["seen_bad"] for t in tasks)


def test_summary_counts_only_errors_after_the_first_as_repeated():
    row = dict(phase="train", family="goals", accident=None, right=True, seen_bad=False, misled=False, human=0, ms=1.0,
               calls=2, tokens=10, tools=1, bad_tools=0)
    end = dict(phase="end", written=1, written_bad=0, alive_bad=0, families_known=1, good_blamed=0, bad_credited=0)
    rows = [dict(row, first=f) for f in (False, True, False)]
    extra = [dict(row, phase=p, first=True) for p in ("similar", "heldout")]
    out = bench.summarise([rows + extra + [end]])
    assert out["repeated_error"] == 0.25 and out["first_try_train"] == 0.333 and out["completed"] == 1.0
