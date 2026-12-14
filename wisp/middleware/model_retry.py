"""Transient model-endpoint failures are retried instead of ending the run (after deer-flow's
llm_error_handling_middleware).

Retried: timeouts, dropped connections, and HTTP 408/409/425/429/5xx/529 unless the body says the quota or balance
ran out (that needs the user, not patience). Not retried: other 4xx (bad request, auth, payment) and anything that
isn't an endpoint failure. Up to ATTEMPTS tries; a timeout only TIMEOUT_ATTEMPTS, since one already took the whole
timeout. Waits honour Retry-After (capped at RETRY_AFTER_MAX seconds), otherwise decorrelated jitter between BASE and CAP.
After the last try the run gets ModelUnavailable, whose text is meant for the user."""
from __future__ import annotations

import asyncio
import random

import httpx

from ..lang import say
from .base import Middleware, ModelCall

ATTEMPTS = 3
TIMEOUT_ATTEMPTS = 2
BASE, CAP = 1.0, 8.0
RETRY_AFTER_MAX = 60.0
RETRY_STATUS = {408, 409, 425, 429, 500, 502, 503, 504, 529}
QUOTA_WORDS = ("insufficient_quota", "quota_exceeded", "billing_hard_limit", "insufficient balance",
               "insufficient_balance", "余额不足")


class ModelUnavailable(RuntimeError):
    """The model endpoint kept failing; str() is a message for the user."""


def kind(e: BaseException) -> str | None:
    """'timeout' | 'transient' for failures worth another try, None otherwise."""
    if isinstance(e, (httpx.TimeoutException, TimeoutError)):
        return "timeout"
    if isinstance(e, (httpx.NetworkError, httpx.RemoteProtocolError, ConnectionError)):
        return "transient"
    if isinstance(e, httpx.HTTPStatusError):
        status = e.response.status_code
        try:
            body = e.response.text.lower()
        except Exception:
            body = ""
        if any(w in body for w in QUOTA_WORDS):
            return None
        if status in RETRY_STATUS or 500 <= status < 600:
            return "transient"
    return None


def retry_after(e: BaseException) -> float | None:
    if not isinstance(e, httpx.HTTPStatusError):
        return None
    raw = e.response.headers.get("retry-after", "")
    try:
        value = float(raw)
    except ValueError:
        return None
    return min(value, RETRY_AFTER_MAX) if value >= 0 else None  # a longer ask waits the cap, never less


def short(e: BaseException) -> str:
    if isinstance(e, httpx.HTTPStatusError):
        return f"HTTP {e.response.status_code}"
    return type(e).__name__


class ModelRetry(Middleware):
    name = "model_retry"

    def __init__(self, sleep=asyncio.sleep, rng: random.Random | None = None):
        self.sleep, self.rng = sleep, rng or random.Random()

    async def wrap_model(self, call: ModelCall, call_next):
        delay, attempt = BASE, 0
        while True:
            attempt += 1
            try:
                return await call_next(call)
            except Exception as e:
                why = kind(e)
                limit = TIMEOUT_ATTEMPTS if why == "timeout" else ATTEMPTS
                if why is None:
                    raise
                db = self.agent.db
                run_id = getattr(call.ctx, "run_id", None)
                if attempt >= limit:
                    db.log("model_retry", f"Model call failed {attempt} times ({short(e)}); giving up", run_id)
                    raise ModelUnavailable(say(
                        db, f"The model service isn't responding ({short(e)}, tried {attempt} times). "
                            "Send your message again in a moment and I'll pick up from here.",
                        f"模型服务暂时没有响应（{short(e)}，连试 {attempt} 次）。稍等一会儿再发一次，我会接着做。")) from e
                wait = retry_after(e)
                if wait is None:
                    delay = self.rng.uniform(BASE, min(CAP, max(BASE, delay * 3)))
                    wait = delay
                db.log("model_retry", f"Model call failed ({short(e)}); retrying in {wait:.1f}s "
                                      f"(attempt {attempt + 1} of {limit})", run_id)
                await self.sleep(wait)
                ctx = call.ctx
                if ctx is not None and ctx.stop_check is not None and (stop := ctx.stop_check()):
                    from ..workflows import WorkflowStopped
                    raise WorkflowStopped(stop)  # cancelled or over budget while waiting
