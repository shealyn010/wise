"""Goal Runner: advances autopilot goals across days, one clean-context background run per wake-up.

Between runs only structured state is carried (steps, next action, blockers, the last few progress-log
entries, budget), never a conversation. Taint travels with that state:

* Goal state is the user's private data, so every goal run starts tainted (egress needs approval).
* A log entry or state field written after the run read outside content (mail, web) is stored as
  untrusted. When fed back it sits inside <untrusted> tags, and the next run starts untrusted too, so a
  paraphrase can't launder injected text into "trusted" memory. Only the user can clear the label.
"""
from __future__ import annotations

import asyncio
import uuid
from datetime import datetime

from .agent import Agent
from .clip import clip
from .db import DB
from .guard import wrap_untrusted
from .tools import RunContext, goal_log

LOG_WINDOW = 8  # progress-log entries fed back to each run
BACKOFF_BASE = 3600  # no wake scheduled: wait 1h, 2h, 4h... while nothing moves
BACKOFF_MAX = 86400
WINDOW = 7 * 86400  # an ongoing goal's budget is per rolling week

ONGOING_NOTE = """This goal is ONGOING (a watch): it never completes, so don't call goal_complete. Each run: look at what
is new since the last run (your log says what you already saw), log what changed and what it means, call goal_notify
only when something is important enough to interrupt the user (at most a few times a day; say what happened, why it
matters and the source), and schedule the next look. Budget: {budget}"""

RUNNER_HEADER = """## Goal Runner
You are advancing one long-running goal in the background. You only see its saved state below, not any
earlier conversation. Do one useful chunk of work now, then record it before you finish:
- goal_log_progress: what you did and learned (this log is your only memory between runs);
- goal_step_done when a step is finished;
- goal_schedule_wake(when, reason) for when to look again (at least 15 minutes ahead),
  or goal_complete / goal_mark_blocked / goal_need_user.
If you finish without scheduling a wake-up you'll be woken again after a back-off.
Your final reply is NOT shown to the user. If you need anything from them, call goal_need_user: it pauses the
goal until they answer, so don't keep waking up to check. If something outside your control blocks the goal
(and the user can't answer it either), call goal_mark_blocked instead of checking back again and again."""


def _fmt(ts: float | None, clock=None) -> str:
    if not ts:
        return "—"
    return (clock.local(ts) if clock else datetime.fromtimestamp(ts)).strftime("%Y-%m-%d %H:%M")


class GoalRunner:
    def __init__(self, db: DB, agent: Agent):
        self.db, self.agent = db, agent
        self.running: dict[int, asyncio.Task] = {}
        agent.hooks.on("user_reply", lambda thread_id, text: self.handle_reply(thread_id, text), name="goals.reply")

    # -- selection --------------------------------------------------------------------
    def due(self, now: float) -> list[dict]:
        rows = self.db.all("SELECT * FROM goals WHERE parent_id IS NULL AND autopilot=1 AND status='active' "
                           "AND run_state='active' AND next_wake_at IS NOT NULL AND next_wake_at<=? "
                           "ORDER BY next_wake_at", (now,))
        return [g for g in rows if not self.is_running(g["id"])]

    def is_running(self, goal_id: int) -> bool:
        job = self.running.get(goal_id)
        return job is not None and not job.done()

    def cancel(self, goal_id: int) -> bool:
        job = self.running.get(goal_id)
        if job is None or job.done():
            return False
        job.cancel()
        return True

    # -- the structured state a run sees -------------------------------------------------
    def state_prompt(self, goal: dict) -> tuple[str, bool]:
        """(prompt block, whether it carries untrusted content)."""
        gid = goal["id"]
        steps = self.db.all("SELECT * FROM goals WHERE parent_id=? ORDER BY position, id", (gid,))
        log = list(reversed(self.db.all("SELECT * FROM goal_log WHERE goal_id=? ORDER BY id DESC LIMIT ?",
                                        (gid, LOG_WINDOW))))
        state_untrusted = bool(goal["state_untrusted"])
        untrusted = state_untrusted or any(e["untrusted"] for e in log)

        def field(label: str, value: str) -> str:
            if not value:
                return f"{label}: —"
            return f"{label}:\n{wrap_untrusted('goal-state', value)}" if state_untrusted else f"{label}: {value}"

        lines = [RUNNER_HEADER, "", f"## Goal #{gid}: {goal['title']}", f"Category: {goal['category']}"]
        if goal["notes"]:
            lines.append(f"Notes from the user: {goal['notes']}")
        lines.append("Steps:")
        lines += [f"[{s['id']}] {'✓' if s['status'] == 'done' else '○'} {s['title']}" for s in steps] or ["(no steps)"]
        lines += [field("Next action", goal["next_action"]), field("Blockers / open question", goal["blockers"])]
        if goal["ongoing"]:
            wakes, tokens = self.window_use(goal)
            budget = f"{wakes} of {goal['budget_wakes']} wake-ups used in the last 7 days before this one"
            if goal["budget_tokens"]:
                budget += f", {tokens} of {goal['budget_tokens']} tokens"
            lines.append(ONGOING_NOTE.format(budget=budget + "."))
        else:
            budget = f"This is wake-up {goal['wakes_used']} of {goal['budget_wakes']}."
            if goal["budget_tokens"]:
                budget += f" Tokens used so far: {goal['tokens_used']} of {goal['budget_tokens']}."
            lines.append(f"Budget: {budget}")
        # What wakes it without a schedule. Found in a real run (2026-12-09): not knowing it would be woken when the
        # server changed, the model polled every hour and spent the week's wake-ups in a day.
        subs = self.db.all("SELECT * FROM subscriptions WHERE owner_kind='goal' AND owner_id=? ORDER BY id", (gid,))
        if subs:
            lines.append("Wakes on its own (no need to poll for these; they don't use the wake-up budget):")
            lines += [f"- when server {s['match_sender'] or 'any'} goes down, degrades or comes back"
                      if s["event"] == "server.changed" else
                      "- when an email arrives" + (f" from {s['match_sender']}" if s["match_sender"] else "")
                      + (f" mentioning {s['match_keywords']}" if s["match_keywords"] else "") for s in subs]
        lines.append("Recent progress log (oldest first):")
        if not log:
            lines.append("(empty: this is the first run)")
        for e in log:
            entry = f"- {_fmt(e['ts'], self.db.clock)} {e['kind']}: {e['text']}"
            lines.append(wrap_untrusted("goal-log", entry) if e["untrusted"] else entry)
        return "\n".join(lines), untrusted

    # -- one wake-up ------------------------------------------------------------------------
    async def run_goal(self, goal_id: int, trigger: str = "schedule") -> dict | None:
        if self.is_running(goal_id) and self.running[goal_id] is not asyncio.current_task():
            raise RuntimeError("goal already running")
        self.running[goal_id] = asyncio.current_task()
        try:
            goal = self.db.get("goals", goal_id)
            if goal is None or goal["parent_id"] is not None or goal["status"] != "active":
                return None
            if reason := self._over_budget(goal):
                self._block(goal, reason)
                return None
            # A week's budget rests scheduled wake-ups only: something that happened (an email, a server going
            # down) still gets its run, capped per day by the scheduler, like for every other goal.
            if goal["ongoing"] and not goal["wake_reason"] and self._rest(goal):
                return None
            now = self.db.clock.now()
            reason = goal["wake_reason"]
            if reason and trigger == "schedule":
                trigger = "event"
            # The wake is consumed: the run must schedule the next one (or the back-off will). Event wakes don't
            # count against the wake budget (outsiders send the mail; a flood mustn't exhaust it) -- the scheduler
            # caps them per day instead, and their tokens still count against the token budget.
            used = goal["wakes_used"] + (0 if trigger == "event" else 1)
            self.db.update("goals", goal_id, wakes_used=used, next_wake_at=None, wake_reason="")
            goal = self.db.get("goals", goal_id)
            extra, untrusted = self.state_prompt(goal)
            if reason:  # composed by Wisp from ids and its own measurements, so it is trusted text
                extra += (f"\n\nWoken early by: {reason}. "
                          + ("Look closer with server_check / server_history." if reason.startswith("server ")
                             else "Read it with mail_read if it matters."))
            run_id = uuid.uuid4().hex[:12]
            grun = self.db.insert("goal_runs", goal_id=goal_id, run_id=run_id, trigger=trigger, started=now,
                                  untrusted=int(untrusted))
            self.agent.bus.publish("goals")
            holder: list[RunContext] = []
            try:
                # Goal state is private data: the run starts tainted, and untrusted if its state is.
                final, _ = await self.agent.background(f"Advance goal #{goal_id}.", goal_id=goal_id,
                                                       extra_system=extra, tainted=True, untrusted=untrusted,
                                                       run_id=run_id, on_ctx=holder.append)
                status = "done"
            except asyncio.CancelledError:
                self.db.update("goal_runs", grun, finished=self.db.clock.now(), status="stopped",
                               summary="Stopped by you")
                self._backoff(self.db.get("goals", goal_id), None)
                self.agent.bus.publish("goals")
                raise
            except Exception as e:  # the goal survives a failed run; it just tries again later
                final, status = f"Failed: {e}", "failed"
                self.db.log("error", f"Goal run failed: {e}", run_id, goal_id=goal_id)
            # Even a failed run spent tokens and may have read outside content: account for it.
            self._after_run(goal_id, holder[0] if holder else None, final, status, grun)
            return self.db.get("goal_runs", grun)
        finally:
            if self.running.get(goal_id) is asyncio.current_task():
                self.running.pop(goal_id, None)

    def _after_run(self, goal_id: int, ctx: RunContext | None, final: str, status: str, grun: int) -> None:
        goal = self.db.get("goals", goal_id)
        if goal is None:
            return
        untrusted = bool(ctx and ctx.untrusted_seen)
        tokens = ctx.tokens if ctx else 0
        self.db.update("goals", goal_id, tokens_used=goal["tokens_used"] + tokens)
        if ctx and not ctx.progress and not ctx.final_state and final.strip() and status == "done":
            # The model didn't log anything: keep its closing words so the next run knows what happened.
            goal_log(self.db, goal_id, "summary", final.strip(), ctx.run_id, untrusted)
        goal = self.db.get("goals", goal_id)
        # The user may already have answered while this run was finishing: keep their "wake now".
        answered = bool(ctx and ctx.final_state == "waiting_user" and goal["run_state"] == "active")
        if goal["status"] == "active" and goal["run_state"] == "active" and not answered:
            if ctx and ctx.wake_scheduled:
                if ctx.progress:
                    self.db.update("goals", goal_id, idle_streak=0)
            else:
                self._backoff(goal, ctx)
            goal = self.db.get("goals", goal_id)
            if reason := self._over_budget(goal):
                self._block(goal, reason)
        for q in (ctx.questions if ctx and not answered else []):
            self._ask_user(goal, q, untrusted)
        if ctx and ctx.final_state == "blocked":
            self._notify(goal, f"Your goal “{goal['title']}” is blocked. See the Goals page.")
        if ctx and ctx.final_state == "done":
            self._notify(goal, f"🎉 Your goal “{goal['title']}” is complete.")
        self.db.update("goal_runs", grun, finished=self.db.clock.now(), status=status, summary=clip(final, 2000, "The full answer is in this run's steps on the Runs page."),
                       steps=ctx.steps if ctx else 0, tokens=tokens, untrusted=int(untrusted))
        self.agent.bus.publish("goals")

    def _backoff(self, goal: dict | None, ctx: RunContext | None) -> None:
        if goal is None or goal["status"] != "active" or goal["run_state"] != "active":
            return
        streak = 0 if (ctx and ctx.progress) else goal["idle_streak"] + 1
        delay = min(BACKOFF_BASE * 2 ** max(streak - 1, 0), BACKOFF_MAX)
        self.db.update("goals", goal["id"], idle_streak=streak, next_wake_at=self.db.clock.now() + delay)
        goal_log(self.db, goal["id"], "system", f"No wake-up was scheduled; trying again in {delay / 3600:g}h.",
                 tainted=False)

    def window_use(self, goal: dict) -> tuple[int, int]:
        """(scheduled wake-ups, tokens) of an ongoing goal in the last 7 days. Event wakes don't count, as for
        finite goals (the scheduler caps them per day)."""
        row = self.db.one("SELECT SUM(trigger != 'event') wakes, SUM(tokens) tokens FROM goal_runs "
                          "WHERE goal_id=? AND started>?", (goal["id"], self.db.clock.now() - WINDOW))
        return int(row["wakes"] or 0), int(row["tokens"] or 0)

    def _over_budget(self, goal: dict) -> str | None:
        if goal["ongoing"]:
            return None  # an ongoing goal waits for its week to free up instead (see _rest)
        if goal["wakes_used"] >= goal["budget_wakes"]:
            return f"Its wake-up budget ({goal['budget_wakes']}) is used up. Raise it on the Goals page to continue."
        if goal["budget_tokens"] and goal["tokens_used"] >= goal["budget_tokens"]:
            return f"Its token budget ({goal['budget_tokens']}) is used up. Raise it on the Goals page to continue."
        return None

    def _rest(self, goal: dict) -> bool:
        """An ongoing goal that used its weekly budget sleeps until the oldest run in the window drops out.
        Returns True when it had to wait (the wake-up is moved, nothing runs now)."""
        wakes, tokens = self.window_use(goal)
        over_tokens = bool(goal["budget_tokens"]) and tokens >= goal["budget_tokens"]
        if wakes < goal["budget_wakes"] and not over_tokens:
            return False
        oldest = self.db.one("SELECT MIN(started) t FROM goal_runs WHERE goal_id=? AND started>?",
                             (goal["id"], self.db.clock.now() - WINDOW))["t"] or self.db.clock.now()
        at = max(oldest + WINDOW, self.db.clock.now() + 900)
        self.db.update("goals", goal["id"], next_wake_at=at)
        what = "token" if over_tokens else "wake-up"
        goal_log(self.db, goal["id"], "system", f"This week's {what} budget is used up; next look at "
                 f"{_fmt(at, self.db.clock)}.", tainted=False)
        self.agent.bus.publish("goals")
        return True

    def _block(self, goal: dict, reason: str) -> None:
        self.db.update("goals", goal["id"], run_state="blocked", blockers=reason, next_wake_at=None)
        goal_log(self.db, goal["id"], "blocked", reason, tainted=False)
        self._notify(goal, f"Your goal “{goal['title']}” paused: {reason}")
        self.agent.bus.publish("goals")

    def _notify(self, goal: dict, text: str) -> None:
        """A short note in Main. Only the goal's title (already in every system prompt) and fixed text."""
        self.agent.post_message(self.db.main_thread_id, "agent", "notice", text, {"goal_id": goal["id"]})

    def goal_thread(self, goal: dict, untrusted: bool = False) -> int:
        tid = goal["thread_id"]
        if tid is None or self.db.get("threads", tid) is None:
            tid = self.db.insert("threads", title=f"Goal: {goal['title']}"[:80], kind="side", tainted=1,
                                 untrusted=int(untrusted), created=self.db.clock.now())
            self.db.update("goals", goal["id"], thread_id=tid)
            self.agent.bus.publish("threads")
        else:
            # The goal's state is private; a question written after outside content was read is outside content.
            self.db.update("threads", tid, tainted=1, **({"untrusted": 1} if untrusted else {}))
        return tid

    def _ask_user(self, goal: dict, question: str, untrusted: bool) -> None:
        tid = self.goal_thread(goal, untrusted)
        self.agent.post_message(tid, "agent", "text", f"❓ {question}", {"goal_id": goal["id"]}, untrusted=untrusted)
        self.agent.post_message(self.db.main_thread_id, "agent", "notice",
                                f"Your goal “{goal['title']}” has a question for you. Answer it in its chat.",
                                {"goal_id": goal["id"], "thread_id": tid})

    # -- the user's answer ----------------------------------------------------------------------
    def handle_reply(self, thread_id: int, text: str) -> bool:
        goal = self.db.one("SELECT * FROM goals WHERE thread_id=? AND parent_id IS NULL", (thread_id,))
        if goal is None or goal["run_state"] != "waiting_user":
            return False
        goal_log(self.db, goal["id"], "user_reply", text)  # the user's own words: trusted
        self.db.update("goals", goal["id"], run_state="active", blockers="", next_wake_at=self.db.clock.now())
        self.agent.post_message(thread_id, "agent", "notice", "Thanks! I'll pick this goal back up on the next run.",
                                {"goal_id": goal["id"]})
        self.agent.bus.publish("goals")
        return True
