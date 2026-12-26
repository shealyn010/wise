import sqlite3

from quota import Quota


def make(limit=2):
    return Quota(sqlite3.connect(":memory:"), limit, now=lambda: 1_000_000.0)


def test_limit():
    q = make()
    assert q.allowed("a")
    q.record("a", 0.1)
    q.record("a", 0.1)
    assert not q.allowed("a")
