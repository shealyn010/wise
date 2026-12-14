"""LoopRun: one background run's state on the LangGraph loop, passed as the graph's context (`context_schema`).

The graph and its middlewares are built once and shared by concurrent runs, so everything that belongs to one run
lives here: the agent and RunContext the Wise methods need, the step counter the step cap reads, the last reply
(the run's result: the legacy loop's `reply`), and the tool gate's bookkeeping (WiseTools)."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

from ..brain import BrainReply
from ..tools import RunContext
from .convert import IdMap


@dataclass
class LoopRun:
    agent: Any
    ctx: RunContext
    goal_run: bool
    max_steps: int
    routed: bool
    idmap: IdMap = field(default_factory=IdMap)
    i: int = 0  # model steps taken (the legacy loop's index)
    last_reply: BrainReply | None = None
    # The tool gate: calls of a batch run one at a time, in order; after one fails none of the rest starts.
    cond: asyncio.Condition = field(default_factory=asyncio.Condition)
    done: set[str] = field(default_factory=set)
    failed: bool = False
