"""Why something went wrong in a run, as far as code can tell without asking a model.

A run's `problems` used to be plain text, so a dead network, a cancelled workflow and a wrong answer all looked the
same to the lesson mechanism, and it "learned" from each of them. Every problem now carries a cause, and only
causes the assistant could have avoided are learned from (LEARNABLE).

`Problem` is a str: everything that shows, stores or compares problems keeps working as before."""
from __future__ import annotations

import re

ANSWER = "answer"  # the result review found the draft wrong or incomplete
CORRECTION = "correction"  # the user said the answer was wrong
PLANNING = "planning"  # step limit, no progress, going in circles
ARGUMENTS = "arguments"  # a tool that doesn't exist, or arguments it can't take
ENVIRONMENT = "environment"  # network, model endpoint, a site that is down
TOOL = "tool"  # a tool failed and the text doesn't say why: not enough to learn from
PERMISSION = "permission"  # the Sentinel or the user said no
STOPPED = "stopped"  # the user cancelled, or a budget ran out
INTERNAL = "internal"  # a bug in Wise, or a verdict that can't be read

LEARNABLE = frozenset({ANSWER, CORRECTION, PLANNING, ARGUMENTS})

_ENVIRONMENT = re.compile(r"\b(5\d\d|408|429)\b|time[d]?[ -]?out|unreachable|connection|network|dns\b|offline|"
                          r"unavailable|超时|网络|连接(失败|不上|中断|被)|断网|无法访问|打不开|服务(不可用|异常)|限流|宕机", re.I)
_ARGUMENTS = ("unknown tool", "invalid arguments for", "bad arguments for", "arguments for")


class Problem(str):
    cause: str

    def __new__(cls, text: str, cause: str = INTERNAL) -> "Problem":
        p = super().__new__(cls, text)
        p.cause = cause
        return p


def cause_of(problem: str) -> str:
    return getattr(problem, "cause", INTERNAL)


def from_text(text: str, otherwise: str, reason: str | None = None) -> Problem:
    """A problem described in words: an outage if `reason` (default: all of the text) reads like one."""
    return Problem(text, ENVIRONMENT if _ENVIRONMENT.search(text if reason is None else reason) else otherwise)


def from_exception(e: BaseException, text: str) -> Problem:
    """A run that ended in an exception."""
    import httpx
    from .agent import STEP_LIMIT
    from .middleware import ModelUnavailable
    from .workflows import WorkflowStopped
    if isinstance(e, WorkflowStopped):
        return Problem(text, STOPPED)
    if isinstance(e, (ModelUnavailable, httpx.HTTPError, TimeoutError, ConnectionError)):
        return Problem(text, ENVIRONMENT)
    return Problem(text, PLANNING if str(e) == STEP_LIMIT else INTERNAL)


def from_tool(name: str, status: str, result: str, escalate: str | None) -> Problem:
    """A tool call that returned an error or a refusal. `escalate` is what the agent noted when it turned the call
    down before running it."""
    text = f"{name}: {result[:200]}"
    if status == "denied":
        return Problem(text, PERMISSION)
    if escalate and escalate.startswith(_ARGUMENTS) and name in escalate:
        return Problem(text, ARGUMENTS)
    return from_text(text, TOOL)
