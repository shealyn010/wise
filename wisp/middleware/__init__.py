"""The run pipeline (see base.py for the stages). `build` fixes the order; to add a stage, write a Middleware in
its own module and put it here. For wrap_model the first one is the outermost."""
from __future__ import annotations

from .base import Middleware, ModelCall, Pipeline
from .context_budget import ContextBudget
from .context_window import ContextWindow
from .deferred_tools import DeferredTools
from .lessons import Lessons
from .memory_recall import MemoryRecall
from .loop_detection import LoopDetection
from .model_retry import ModelRetry, ModelUnavailable
from .model_trace import ModelTrace
from .output_limit import OutputLimit
from .plan_execute import PlanAndExecute
from .private_memory import PrivateMemory
from .tool_output import ToolOutput

__all__ = ["Middleware", "ModelCall", "Pipeline", "ModelUnavailable", "build"]


def build(agent) -> Pipeline:
    pipeline = Pipeline([
        ModelTrace(),      # model: one span and one usage row per call (outermost: includes retries)
        ModelRetry(),      # model: transient endpoint failures are retried with backoff
        OutputLimit(),     # model: a reply cut at the output limit never runs half-written tool calls
        DeferredTools(),   # model: rarely used tool schemas stay out until loaded; tool_search
        ContextWindow(),   # model: fit the model's window (counting the tools sent); one retry on overflow
        PrivateMemory(),   # step: always-on memory taints a chat run
        MemoryRecall(),    # request: the memories relevant to this request, as a note after the history
        ContextBudget(),   # step: old tool results are cleared once they outgrow the budget
        ToolOutput(),      # tool: redact, clip, label and scan what a tool returned (before anyone reads it)
        LoopDetection(),   # tool/step: the same call with the same result over and over is stopped
        PlanAndExecute(),  # request/step: a plan for long requests, revised when it stalls
        Lessons(),         # request: Reflexion lessons in and out (off by default)
    ], log=lambda text: agent.db.log("error", text))
    pipeline.setup(agent)
    return pipeline
