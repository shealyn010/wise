from datetime import datetime

import pytest

from schedule import due, next_run

T = datetime(2030, 1, 1, 9)


def test_next_run():
    assert next_run("daily", T) == datetime(2030, 1, 2, 9)
    assert next_run("weekly", T) == datetime(2030, 1, 8, 9)
    assert next_run("biweekly", T) == datetime(2030, 1, 15, 9)
    with pytest.raises(ValueError):
        next_run("hourly", T)


def test_due():
    items = [{"repeat": "daily", "last": T}, {"repeat": "weekly", "last": T}]
    assert due(items, datetime(2030, 1, 2, 9)) == items[:1]
