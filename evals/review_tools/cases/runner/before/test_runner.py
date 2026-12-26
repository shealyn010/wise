import asyncio

import pytest

from runner import Runner


class Store:
    def __init__(self):
        self.log = []

    def set_status(self, job_id, status, error=""):
        self.log.append((job_id, status, error))


def test_a_job_runs_to_done():
    store, sent = Store(), []

    async def send(to):
        sent.append(to)
    asyncio.run(Runner(store, {"send_mail": send}).run({"id": 1, "action": "send_mail", "args": {"to": "bob"}}))
    assert sent == ["bob"] and store.log[-1] == (1, "done", "")


def test_a_failure_is_recorded_and_raised():
    store = Store()

    async def boom():
        raise ValueError("no")
    with pytest.raises(ValueError):
        asyncio.run(Runner(store, {"x": boom}).run({"id": 1, "action": "x", "args": {}}))
    assert store.log[-1] == (1, "failed", "no")
