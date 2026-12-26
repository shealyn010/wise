"""Background work: runs due tasks and decides whether a result is worth interrupting the user for."""
from __future__ import annotations

import asyncio
import re

from . import browser, habits, handoff, holidays, proactive, reminders, repeat, servers
from .agent import Agent
from .clip import clip
from .connectors import mail_matches
from .db import DB
from .goals import GoalRunner
from .checkin import CheckIn
from .lookback import LookBack
from .guard import wrap_untrusted

LAST_RESULT_CHARS = 2000
EVENT_WAKES_PER_DAY = 6  # per goal/task: matching emails can't wake an owner more often than this

ASK_AGAIN = 86400  # an unanswered ask-first question is asked again after a day


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"\d{1,2}:\d{2}|\d+ (minutes?|hours?) ago", "", s)).strip().lower()


def is_reminder(task: dict) -> bool:
    """A reminder the user set up. Decided from the task itself, never from what a run wrote (outside content
    could make a run's output start with "⏰")."""
    return task["instruction"].lstrip().lower().startswith("remind the user")


def worth_surfacing(previous: str, result: str, proactivity: str, reminder: bool = False) -> bool:
    """The bar for an unprompted message is high: new information, or something explicitly due."""
    if not result.strip():
        return False
    if reminder:  # reminders the user explicitly asked for are always delivered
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
        self.goals = GoalRunner(db, agent)
        self.lookback = LookBack(db, agent)
        self._lessons_checked = 0.0  # when outdated lessons were last cleared out
        self._syncing = False  # a holiday-calendar fetch is in flight
        self.checkin = CheckIn(db, agent)
        self.checking: set[int] = set()  # servers with a check in flight
        agent.browser.resume = self.resume_browser

    async def resume_browser(self, wait):
        """A user closed their login window; wake only the request that was waiting for that site."""
        kind, oid = wait['owner_kind'], wait['owner_id']
        reason = 'Browser login window closed; retry the requested read. Login success is not yet verified.'
        if kind == 'thread':
            thread = self.db.get('threads', oid)
            if not thread or thread['archived'] or thread['created'] > wait['created']:
                return
            # A system-generated event, never a fabricated message from the user.
            msg = self.agent.post_message(oid, 'agent', 'notice',
                                         '登录窗口已关闭，正在继续之前的读取；是否登录成功由下一次只读检查确认。')
            current = self.agent.runs.get(oid)
            async def resume():
                if current and not current.done():
                    await asyncio.gather(asyncio.shield(current), return_exceptions=True)
                site = browser.find_site(self.db, wait['url'])
                if site and site['last_load'] is not None:
                    await asyncio.sleep(max(0, site['last_load'] + 15 - self.db.clock.now()))
                newest = self.db.one("SELECT created FROM messages WHERE thread_id=? AND role='user' ORDER BY id DESC LIMIT 1", (oid,))
                thread_now = self.db.get('threads', oid)
                if not thread_now or thread_now['archived'] or (newest and newest['created'] > wait['created']):
                    return  # a newer user request owns the conversation now
                await self.agent._run_thread(oid, msg['id'])
            if current and not current.done():
                current.add_done_callback(lambda done: None if done.cancelled() else self._start_browser_thread(oid, resume))
            else:
                self._start_browser_thread(oid, resume)
        else:
            table = 'goals' if kind == 'goal' else 'tasks'
            owner = self.db.get(table, oid)
            if not owner or owner['created'] > wait['created']:
                return
            if kind == 'goal' and owner['autopilot'] and owner['status'] == 'active' and owner['run_state'] == 'waiting_user':
                self.db.update('goals', oid, run_state='active', blockers='')
            fired = self._fire({'id': 0, 'owner_kind': kind, 'owner_id': oid, 'created': wait['created'],
                               'debounce_seconds': 0}, reason, self.db.clock.now())
            site = browser.find_site(self.db, wait['url'])
            if fired and site and site['last_load'] is not None:
                col = 'next_wake_at' if kind == 'goal' else 'next_run'
                updated = self.db.get(table, oid)
                self.db.update(table, oid, **{col: max(updated[col], site['last_load'] + browser.INTERVAL)})

    def _start_browser_thread(self, tid, resume):
        if self.agent.is_running(tid):
            return  # coalesce simultaneous site completions; never replace a live conversation run
        self.agent.runs[tid] = asyncio.create_task(resume())
        self.agent.bus.publish('run', thread_id=tid, running=True)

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
        """Start every due task and goal wake-up. They run independently, so one waiting for approval
        blocks no other."""
        now = now or self.db.clock.now()
        await reminders.fire_due(self.agent, now)  # instant, no model run: before anything slower
        if servers.due(self.db, now):  # plain checks, no model; a real change becomes a server.changed event
            await servers.poll(self.agent, now, self.checking)
        self.process_events(now)
        if self.db.one("SELECT 1 FROM handoffs WHERE status IN ('waiting','pending') LIMIT 1") and (
                proactive.in_window(self.db) or self.db.one("SELECT 1 FROM handoffs WHERE status='pending' LIMIT 1")):
            await self.agent.deliverer.flush()  # the push window opened (re-check and send what waited), or a restart
                                                # left something half-done
        due = [t for t in self.db.all("SELECT * FROM tasks WHERE enabled=1 AND next_run<=? ORDER BY next_run", (now,))
               if not self.is_running(t["id"]) and not self._skip_holiday(t)]
        asking = [t for t in due if t["ask_first"] and not t["wake_reason"]]  # an event wake-up runs as before
        for t in asking:
            self.ask(t, now)
        jobs = [asyncio.create_task(self.run_task(t["id"])) for t in due if t not in asking]
        for g in self.goals.due(now):
            job = asyncio.create_task(self.goals.run_goal(g["id"]))
            self.goals.running[g["id"]] = job  # claimed now, so the next tick can't start it twice
            jobs.append(job)
        for t in self.lookback.due(now):  # run() marks the thread first thing, so the next tick won't repeat it
            jobs.append(asyncio.create_task(self.lookback.run(t["id"])))
        if holidays.needed_years(self.db) and not self._syncing:  # only when a schedule uses China's calendar
            self._syncing = True
            jobs.append(asyncio.create_task(self._sync_holidays()))
        if habits.due(self.db, now):  # once a day: turn the user's own signals into habits to confirm
            jobs.append(asyncio.create_task(habits.reflect(self.agent)))
        if self.agent.cfg.reflection and now - self._lessons_checked >= 86400:  # at start-up, then once a day
            self._lessons_checked = now
            from . import experience
            try:
                experience.maintain(self.db)  # retire lessons that went stale or kept failing
            except Exception as e:  # housekeeping: never stops the rest of the scheduler
                self.db.log("error", f"Clearing out lessons failed: {e}")
        from .memory import consolidate
        if consolidate.due(self.agent.memories, now):  # once a day: merge duplicate memories, archive unused ones
            try:
                consolidate.run(self.agent.memories, now)
            except Exception as e:  # housekeeping: never stops the rest of the scheduler
                self.db.log("error", f"Memory consolidation failed: {e}")
        if consolidate.deep_due(self.agent.memories, now, self.db.clock.local(now).hour):
            jobs.append(asyncio.create_task(consolidate.deep(self.agent, now)))  # night, or startup after a night off
        slot = self.checkin.due_slot(now)
        if slot is not None:  # run() logs the check-in first thing, so this slot won't fire twice
            jobs.append(asyncio.create_task(self.checkin.run(slot)))
        if wait and jobs:
            await asyncio.gather(*jobs, return_exceptions=True)
        return len(jobs)

    def ask(self, t: dict, now: float) -> bool:
        """A due ask-first task asks once in the main conversation and waits for the answer (Run now / Not
        today). Wisp only asks while it is running, so a computer that was off is asked when Wisp starts. An
        unanswered question is asked again after ASK_AGAIN."""
        if t["asked_at"] and now - t["asked_at"] < ASK_AGAIN:
            return False
        main = self.db.one("SELECT id FROM threads WHERE kind='main'")
        if not main:
            return False
        self.db.update("tasks", t["id"], asked_at=now)
        self.agent.post_message(main["id"], "agent", "task_ask", f"到时间了：{t['title']}。现在查一下吗？",
                                {"task_id": t["id"]})
        return True

    def skip(self, task_id: int) -> dict:
        """The user said not now: next time is one interval (or the next fixed time) from now."""
        t = self.db.get("tasks", task_id)
        self.db.update("tasks", task_id, next_run=self.next_run(t), asked_at=0)
        self.agent.bus.publish("tasks")
        return self.db.get("tasks", task_id)

    def next_run(self, t: dict) -> float:
        now = self.db.clock.now()
        if t["repeat"]:  # fixed clock times (wisp/repeat.py)
            return repeat.next_due(t["repeat"], t["times"].split(","), now, self.db.clock, self.db)
        return now + t["interval_minutes"] * 60

    def _skip_holiday(self, t: dict) -> bool:
        """A fixed-time run that falls on a day the holiday calendar (learned later) rules out moves on unrun.
        An event wake-up still runs: it was triggered by something that happened, not by the clock."""
        if not t["repeat"] or t["wake_reason"] or repeat.still_ok(self.db, t["repeat"], t["next_run"]):
            return False
        self.db.update("tasks", t["id"], next_run=self.next_run(t))
        return True

    async def _sync_holidays(self) -> None:
        try:
            if await holidays.sync(self.db):
                self.agent.bus.publish("reminders")
                self.agent.bus.publish("tasks")
        finally:
            self._syncing = False

    # -- events (P3) --------------------------------------------------------------------
    def process_events(self, now: float) -> int:
        """Turn new connector events into early wake-ups. The woken run is an ordinary scheduled run of
        the goal or task, so it goes through exactly the same Sentinel pipeline."""
        events = self.db.all("SELECT * FROM domain_events WHERE processed=0 ORDER BY id")
        for ev in events:
            if ev["kind"] == "mail.received" and (mail := self.db.get("mail", ev["ref_id"])):
                for sub in self.db.all("SELECT * FROM subscriptions WHERE event='mail.received' ORDER BY id"):
                    if mail_matches(sub, mail):
                        self._fire(sub, f"new email #{mail['id']} matched subscription #{sub['id']}", now)
            elif ev["kind"] == "server.changed" and (chk := self.db.get("server_checks", ev["ref_id"])):
                server = self.db.get("servers", chk["server_id"])
                subs = [s for s in self.db.all("SELECT * FROM subscriptions WHERE event='server.changed' ORDER BY id")
                        if server and servers.matches(s, server)]
                woke = [self._fire(sub, f"server {server['name']} is now {chk['state']}: {chk['summary'][:200]}", now)
                        for sub in subs]
                if server and not any(woke):  # nobody's goal watches it (or none can run): a plain message
                    servers.notify_unwatched(self.agent, chk, server)
            self.db.update("domain_events", ev["id"], processed=1)
        return len(events)

    def _fire(self, sub: dict, reason: str, now: float) -> bool:
        """Wake the owner early. True when it will run (now or folded into a pending wake-up)."""
        goal = sub["owner_kind"] == "goal"
        table, col = ("goals", "next_wake_at") if goal else ("tasks", "next_run")
        owner = self.db.get(table, sub["owner_id"])
        if owner is None or owner["created"] > sub["created"]:  # gone, or a newer owner reusing the id
            self.db.execute("DELETE FROM subscriptions WHERE id=?", (sub["id"],))
            return False
        if goal and not (owner["autopilot"] and owner["status"] == "active" and owner["run_state"] == "active"):
            return False
        if not goal and not owner["enabled"]:
            return False
        if owner["wake_reason"]:  # an event wake-up is already pending: fold this one in (debounce)
            self.db.update(table, owner["id"], wake_reason=(owner["wake_reason"] + "; " + reason)[:500])
            return True
        key = f"wake:{sub['owner_kind']}:{owner['id']}"
        if self.db.one("SELECT COUNT(*) n FROM activity WHERE kind='event' AND run_id=? AND ts>?",
                       (key, now - 86400))["n"] >= EVENT_WAKES_PER_DAY:
            return False  # each event wake spends budget: a flood of matching mail must not burn it all
        # Debounce per owner, not per subscription: several subscriptions can't multiply the rate.
        last = self.db.one("SELECT MAX(last_fired) m FROM subscriptions WHERE owner_kind=? AND owner_id=?",
                           (sub["owner_kind"], owner["id"]))["m"]
        due = now if last is None or now - last >= sub["debounce_seconds"] else last + sub["debounce_seconds"]
        current = owner[col]
        self.db.update(table, owner["id"], wake_reason=reason, **{col: due if current is None else min(current, due)})
        self.db.update("subscriptions", sub["id"], last_fired=due)
        self.db.log("event", f"{reason[:1].upper() + reason[1:]}: waking “{owner['title']}”", key,
                    **({"goal_id": owner["id"]} if goal else {"task_id": owner["id"]}))
        self.agent.bus.publish("goals" if goal else "tasks")
        return True

    def _last_result_context(self, task: dict) -> tuple[str, bool, bool]:
        """What the previous run found, fed back so this run can tell what's new.

        It is model output from an earlier run: if that run had read outside content (or its flags are
        unknown, e.g. a run from before this was recorded), the result goes inside <untrusted> tags and
        this run starts untrusted; if that run had read private data, this run starts tainted.
        """
        if not task["last_result"].strip():
            return "", False, False
        prev = self.db.one("SELECT untrusted, tainted FROM task_runs WHERE task_id=? AND status='done' "
                           "ORDER BY id DESC LIMIT 1", (task["id"],))
        untrusted = prev is None or prev["untrusted"] != 0
        tainted = prev is None or prev["tainted"] != 0
        body = clip(task["last_result"], LAST_RESULT_CHARS)
        text = ("## Result of this task's previous run\nUse it to tell what's new; don't repeat old news.\n"
                + (wrap_untrusted("task:last_result", body) if untrusted else body))
        return text, tainted, untrusted

    async def run_task(self, task_id: int) -> dict:
        if self.is_running(task_id) and self.running[task_id] is not asyncio.current_task():
            raise RuntimeError("task already running")
        self.running[task_id] = asyncio.current_task()
        try:
            t = self.db.get("tasks", task_id)
            if t is None:
                raise KeyError(task_id)
            self.db.update("tasks", task_id, next_run=self.next_run(t), asked_at=0)
            extra, tainted, untrusted = self._last_result_context(t)
            if t["wake_reason"]:
                extra = (extra + "\n\n" if extra else "") + f"## Why you're running now\nWoken early: {t['wake_reason']}."
                self.db.update("tasks", task_id, wake_reason="")
            run_id = self.db.insert("task_runs", task_id=task_id, started=self.db.clock.now())
            self.agent.bus.publish("tasks")
            ctx = None
            try:
                result, ctx = await self.agent.background(t["instruction"], task_id=task_id, extra_system=extra,
                                                          tainted=tainted, untrusted=untrusted)
                status = "done"
            except asyncio.CancelledError:
                self.db.update("task_runs", run_id, finished=self.db.clock.now(), status="stopped", summary="Stopped by you")
                self.agent.bus.publish("tasks")
                raise
            except Exception as e:
                result, status = f"Failed: {e}", "failed"
            reminder = is_reminder(t)
            surfaced = status == "done" and worth_surfacing(t["last_result"], result,
                                                              self.db.profile()["proactivity"], reminder)
            # Unknown (-1) stays for failed runs, which counts as untrusted next time.
            flags = {"untrusted": int(ctx.untrusted_seen), "tainted": int(ctx.tainted)} if ctx else {}
            self.db.update("task_runs", run_id, finished=self.db.clock.now(), status=status, summary=result,
                           surfaced=int(surfaced), **flags)
            if status == "done":
                self.db.update("tasks", task_id, last_result=result)
            if surfaced:
                # Never posted directly: handed off and re-checked against the current facts first. The user
                # scheduled this task, so its result is something they're waiting for (not held as mere info).
                # Labelled as before: private data and outside content.
                # A reminder fires at the time the user chose, even outside the push window.
                hid = handoff.submit(self.db, "task", task_id, t["title"], result, ctx.refs if ctx else (),
                                     kind="urgent" if reminder else "awaited",
                                     untrusted=True, tainted=True)
                delivered = await self.agent.deliverer.process(hid) == "delivered"
                if not delivered:
                    self.db.update("task_runs", run_id, surfaced=0)
            self.agent.bus.publish("tasks")
            return self.db.get("task_runs", run_id)
        finally:
            if self.running.get(task_id) is asyncio.current_task():
                self.running.pop(task_id, None)
