"""Reproduces the five problems left open by the review of 2026-12-26, with the code as it is. Uses a temporary database.

    .venv/Scripts/python -X utf8 experiments/lesson_recall/open_problems.py
"""
import json
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parents[1]), str(HERE.parents[1] / "tests")]
import compare  # noqa: E402
from evals import check  # noqa: E402
from evals.lessons import retrieval as R  # noqa: E402
from wisp import experience as X  # noqa: E402
from wisp.db import DB  # noqa: E402
from wisp.memory.store import MemoryStore  # noqa: E402


def fresh(tmp):
    fresh.n = getattr(fresh, "n", 0) + 1
    return DB(Path(tmp) / f"{fresh.n}.db")


def lesson(db, text, trigger, asked, status="active"):
    lid = X.add(db, text, trigger, "t", "t", False, asked=asked)
    db.update("experiences", lid, status=status)
    return lid


with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
    print("A. forgetting a topic leaves it in lessons")
    db = fresh(tmp)
    lesson(db, "安排朵朵的钢琴课时，先核对周三晚上是否和家长会冲突。", "钢琴课安排 时间冲突", "朵朵的钢琴课帮我排一下时间")
    store = MemoryStore(db)
    db.insert("memories", ns=store.ns, kind="fact", content="朵朵每周三上钢琴课", status="active", trust="user_said",
              created=db.clock.now(), updated=db.clock.now())
    print("   memories forgotten:", len(store.forget("钢琴课")))
    r = db.one("SELECT text, asked FROM experiences")
    print("   lesson afterwards:", dict(r))
    print("   shown to the model again:", "钢琴课" in X.block(X.retrieve(db, "朵朵的钢琴课下周几点")))

    print("B. sharing a noun is enough")
    m = R.measure(compare.ask([compare.new_set("first")], lambda q, x: X.similarity(q, x)))
    print("  ", m["counts"], m["right_by_kind"])

    print("C. a lesson without `asked` is pushed out")
    for old in ("", "我上个月在超市花了多少钱"):
        db = fresh(tmp)
        for t in ("打车", "外卖", "水电"):
            lesson(db, f"{t}费用要剔除退款", f"{t}支出 退款", f"我上个月{t}花了多少钱")
        want = lesson(db, "小票要按店名分开列。", "购物 花了 店名", old)
        q = "这个月超市花了多少钱"
        got = X.retrieve(db, q)
        print(f"   asked={'yes' if old else 'no '}  found={want in [r['id'] for r in got]}  scores",
              {r["text"][:4]: round(X.similarity(q, r), 2) for r in X.live(db)})

    print("D. how much worse a change may be and still pass")
    base = json.loads((HERE.parents[1] / "evals" / "baseline.json").read_text(encoding="utf-8"))
    for name, b in base["metrics"].items():
        if b["class"] == "quality" and check.spare(b["n"]):
            top = b["bad"] + check.spare(b["n"])
            passes = [check.judge({name: b}, {name: {**b, "bad": n}})[0]["ok"] for n in (top, top + 1)]
            print(f"   {name}: {b['bad']} -> {top} of {b['n']} passes={passes[0]}, one more passes={passes[1]}")
