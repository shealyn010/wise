"""Background work: runs due tasks and decides whether a result is worth interrupting the user for."""
from __future__ import annotations

import asyncio
import re

from .agent import Agent
from .db import DB


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"\d{1,2}:\d{2}|\d+ (minutes?|hours?) ago", "", s)).strip().lower()


def worth_surfacing(previous: str, result: str, proactivity: str) -> bool:
    """The bar for an unprompted message is high: new information, or something explicitly due."""
    if not result.strip():
        return False
    if result.startswith("⏰"):  # reminders the user explicitly asked for are always delivered
        return True
    if proactivity == "off":
        return False
    if result.lstrip().upper().startswith("NOTHING NEW") or "nothing new" in result.lower():
        return False
    changed = _norm(previous) != _norm(result)
    if proactivity == "low":
        return changed and bool(re.search(r"⚠|urgent|due|deadline|important", result, re.I))
    return changed


class Scheduler:
    def __init__(self, db: DB, agent: Agent, tick: float = 10):
        self.db, self.agent, self.tick = db, agent, tick
        self._task: asyncio.Task | None = None
        self.running: dict[int, asyncio.Task] = {}  # task_id -> the job running it

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _loop(self) -> None:
        while True:
            try:
                await self.run_due(wait=False)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # never let the scheduler die
                self.db.log("error", f"Scheduler error: {e}")
            await asyncio.sleep(self.tick)

    def is_running(self, task_id: int) -> bool:
        job = self.running.get(task_id)
        return job is not None and not job.done()

    def cancel(self, task_id: int) -> bool:
        job = self.running.get(task_id)
        if job is None or job.done():
            return False
        job.cancel()
        return True

    async def stop_task(self, task_id: int) -> bool:
        job = self.running.get(task_id)
        if not self.cancel(task_id):
            return False
        try:
            await job
        except (asyncio.CancelledError, Exception):
            pass
        return True

    async def run_due(self, now: float | None = None, wait: bool = True) -> int:
        """Start every due task. Tasks run independently, so one waiting for approval blocks no other."""
        now = now or self.db.clock.now()
        due = [t for t in self.db.all("SELECT * FROM tasks WHERE enabled=1 AND next_run<=? ORDER BY next_run", (now,))
               if not self.is_running(t["id"])]
        jobs = [asyncio.create_task(self.run_task(t["id"])) for t in due]
        if wait and jobs:
            await asyncio.gather(*jobs, return_exceptions=True)
        return len(jobs)

    async def run_task(self, task_id: int) -> dict:
        if self.is_running(task_id) and self.running[task_id] is not asyncio.current_task():
            raise RuntimeError("task already running")
        self.running[task_id] = asyncio.current_task()
        try:
            t = self.db.get("tasks", task_id)
            if t is None:
                raise KeyError(task_id)
            self.db.update("tasks", task_id, next_run=self.db.clock.now() + t["interval_minutes"] * 60)
            run_id = self.db.insert("task_runs", task_id=task_id, started=self.db.clock.now())
            self.agent.bus.publish("tasks")
            try:
                result = await self.agent.run_background(t["instruction"], task_id=task_id)
                status = "done"
            except asyncio.CancelledError:
                self.db.update("task_runs", run_id, finished=self.db.clock.now(), status="stopped", summary="Stopped by you")
                self.agent.bus.publish("tasks")
                raise
            except Exception as e:
                result, status = f"Failed: {e}", "failed"
            surfaced = status == "done" and worth_surfacing(t["last_result"], result,
                                                              self.db.profile()["proactivity"])
            self.db.update("task_runs", run_id, finished=self.db.clock.now(), status=status, summary=result,
                           surfaced=int(surfaced))
            if status == "done":
                self.db.update("tasks", task_id, last_result=result)
            if surfaced:
                # A background summary carries private data and outside content into Main's history.
                self.db.update("threads", self.db.main_thread_id, tainted=1, untrusted=1)
                self.agent.post_message(self.db.main_thread_id, "agent", "proactive", result,
                                        {"task_id": task_id, "task_title": t["title"]})
                self.db.log("proactive", f"Told you about “{t['title']}”", None, task_id=task_id)
            self.agent.bus.publish("tasks")
            return self.db.get("task_runs", run_id)
        finally:
            if self.running.get(task_id) is asyncio.current_task():
                self.running.pop(task_id, None)
