"""Runs queued jobs, each with a time limit; a job that times out is tried again."""
import asyncio
import logging

log = logging.getLogger(__name__)
ATTEMPTS = 3
WAIT = 1.0  # seconds before the second attempt, doubled each time


class Runner:
    def __init__(self, store, actions, timeout: float = 30.0, sleep=asyncio.sleep):
        self.store, self.actions, self.timeout, self.sleep = store, actions, timeout, sleep

    async def run(self, job: dict) -> None:
        """Run one job. Actions include sending mail and paying invoices."""
        self.store.set_status(job["id"], "running")
        error = ""
        try:
            for attempt in range(ATTEMPTS):
                try:
                    await asyncio.wait_for(self.actions[job["action"]](**job["args"]), self.timeout)
                    break
                except asyncio.TimeoutError:
                    error = f"timed out after {self.timeout}s"
                    log.warning("job %s timed out (attempt %d)", job["id"], attempt + 1)
                    await self.sleep(WAIT * 2 ** attempt)
        except Exception as e:
            log.exception("job %s failed", job["id"])
            self.store.set_status(job["id"], "failed", error=str(e))
            raise
        self.store.set_status(job["id"], "done", error=error)

    def start(self, job: dict) -> None:
        """Run a job in the background."""
        asyncio.create_task(self.run(job))
