"""Runs queued jobs one after another."""
import logging

log = logging.getLogger(__name__)


class Runner:
    def __init__(self, store, actions):
        self.store, self.actions = store, actions

    async def run(self, job: dict) -> None:
        self.store.set_status(job["id"], "running")
        try:
            await self.actions[job["action"]](**job["args"])
        except Exception as e:
            log.exception("job %s failed", job["id"])
            self.store.set_status(job["id"], "failed", error=str(e))
            raise
        self.store.set_status(job["id"], "done")
