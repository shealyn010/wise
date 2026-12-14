"""BrainChatModel: the chat model LangGraph's model node calls, a thin shell around a Wise brain.

The model node (and so LangChain's callbacks, and whatever wraps `handler`) really makes every step's model call,
but the brain receives exactly what pipeline.call_model shaped: the ModelCall rides in through `model_settings`
(LangChain binds them as keyword arguments of the call) and the brain is called with its messages and tool schemas,
untouched. The LangChain messages the node passes in are a view of the same request, for observers only.
Exceptions come out as the original objects, so ModelRetry (outside this call) still sees kind and Retry-After."""
from __future__ import annotations

from typing import Any

from langchain_core.language_models import BaseChatModel
from langchain_core.outputs import ChatGeneration, ChatResult

from ..agent import _complete
from .convert import IdMap, reply_to_ai


class BrainChatModel(BaseChatModel):
    brain: Any = None
    # Never LangChain's global LLM cache (set_llm_cache): a hit would skip the brain, its usage and trace rows, and
    # hand two steps one BrainReply object. Caching, where there is any, is the brain's business.
    cache: bool | None = False

    @property
    def _llm_type(self) -> str:
        return "wisp-brain"

    def _generate(self, messages, stop=None, run_manager=None, **kw) -> ChatResult:
        raise NotImplementedError("BrainChatModel is async only (background runs are)")

    def bind_tools(self, tools, **kw):
        return self.bind(**kw)  # the schemas come in the ModelCall, as Wise shaped them, not from LangChain

    async def _agenerate(self, messages, stop=None, run_manager=None, **kw) -> ChatResult:
        call = kw["wise_call"]
        reply = await _complete(call)  # the innermost call of the legacy loop too
        # Ids here only label the node's own output: the message that enters the state is made from the step's
        # final reply (Wise's stages may still edit or replace this one).
        return ChatResult(generations=[ChatGeneration(message=reply_to_ai(reply, IdMap()))])
