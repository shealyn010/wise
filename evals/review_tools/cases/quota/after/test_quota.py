import sqlite3

from quota import Quota


def make(limit=2, budget=None):
    return Quota(sqlite3.connect(":memory:"), limit, budget, now=lambda: 1_000_000.0)


def test_limit():
    q = make()
    assert q.allowed("a")
    q.record("a", 0.1)
    q.record("a", 0.1)
    q.record("a", 0.1)
    assert not q.allowed("a")


def test_spent():
    q = make()
    q.record("a", 0.25)
    q.record("a", 0.5)
    assert q.spent("a") == 0.75 and q.spent("b") == 0
