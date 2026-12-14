"""background()'s step loop on a LangGraph graph built by LangChain's `create_agent` (WISP_LANGGRAPH_LOOP=1).

What comes from LangChain/LangGraph: the loop itself (the model node, the tools node with one task per tool call and
ToolMessages kept in call order, the `add_messages` state, `jump_to` to end the run), the per-run context
(`context_schema`), the model-node entry every model call goes through (`handler`), and a call-limit backstop
(ModelCallLimitMiddleware). What stays Wise's, called whole rather than re-implemented: a step's routing and redo
(Agent._step), tool exposure and stop checks (Agent._think), the model-call stages (pipeline.call_model: trace,
retry, output limit, deferred tools, context window), tool execution (Agent.execute_tool: approvals, idempotency,
tool output) and the step stages (before_step, tail_notes, after_tools). LangChain's own versions of those
(ModelRetryMiddleware, SummarizationMiddleware, HumanInTheLoopMiddleware...) don't keep Wise's semantics, and two
copies of the same rules would drift apart; the legacy loop (Agent._native_loop) calls the very same methods.

Brains still get Wise's own message dicts, byte for byte, and their BrainReply comes back as the same object.

    convert.py     Wise dicts <-> LangChain messages; tool-call ids made unique for LangGraph
    model.py       BrainChatModel: the chat model in the model node, calling the brain with the exact ModelCall
    run.py         LoopRun: one run's state (the graph's context)
    middleware.py  WiseLoop (step cap, before_step/after_tools, the step) and WiseTools (tools one at a time)
    loop.py        graph_for (cached graph) and run_loop (what background() calls)
"""
