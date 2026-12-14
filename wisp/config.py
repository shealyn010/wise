"""Runtime configuration, read from environment variables (all optional)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _bool(v: str | None, default: bool = False) -> bool:
    if v is None:
        return default
    return v.strip().lower() in {"1", "true", "yes", "on"}


def _int(v: str | None, default: int = 0) -> int:
    try:
        return int(v) if v is not None and v.strip() else default
    except ValueError:
        return default


# Defaults per brain. DeepSeek's V4 models think before answering, and its API rejects a replayed assistant
# message without `reasoning_content` (tool-call turns must carry the original reasoning back).
# context_window: the model's window in tokens, 0 = unknown (a local llama-server's n_ctx varies; it is learned from
# the first "context exceeded" error, see wisp/middleware/context_window.py).
BRAIN_PRESETS = {
    "openai": {"base_url": "http://127.0.0.1:8080/v1", "model": "local", "key_env": None,
               "reasoning_replay": False, "context_window": 0},
    "deepseek": {"base_url": "https://api.deepseek.com", "model": "deepseek-v4-pro", "key_env": "DEEPSEEK_API_KEY",
                 "reasoning_replay": True, "context_window": 128000},
}


@dataclass
class Config:
    data_dir: Path = field(default_factory=lambda: Path(os.environ.get("WISP_DATA_DIR", "data")))
    # "demo" = deterministic offline brain; "openai" = any OpenAI-compatible endpoint (local llama-server
    # running Qwen, OpenAI, ...); "deepseek" = the DeepSeek API preset (see BRAIN_PRESETS).
    brain: str = field(default_factory=lambda: os.environ.get("WISP_BRAIN", "demo"))
    # Empty means "use the preset's default" (see llm_settings()).
    llm_base_url: str = field(default_factory=lambda: os.environ.get("WISP_LLM_BASE_URL", ""))
    llm_model: str = field(default_factory=lambda: os.environ.get("WISP_LLM_MODEL", ""))
    llm_api_key: str = field(default_factory=lambda: os.environ.get("WISP_LLM_API_KEY", ""))
    # The model's context window in tokens; 0 = the preset's value (see BRAIN_PRESETS).
    llm_context_window: int = field(default_factory=lambda: _int(os.environ.get("WISP_LLM_CONTEXT_WINDOW")))
    # Model tiers (P4). Each is a brain kind ("deepseek", "openai" or "demo"), with optional
    # WISP_PLANNER_{BASE_URL,MODEL,API_KEY,CONTEXT_WINDOW} / WISP_EXECUTOR_{...} overrides.
    # Neither set: one brain (WISP_BRAIN).
    planner: str = field(default_factory=lambda: os.environ.get("WISP_PLANNER", ""))
    executor: str = field(default_factory=lambda: os.environ.get("WISP_EXECUTOR", ""))
    llm_timeout: float = field(default_factory=lambda: float(os.environ.get("WISP_LLM_TIMEOUT", "300")))
    scheduler_tick: float = field(default_factory=lambda: float(os.environ.get("WISP_TICK_SECONDS", "10")))
    scheduler_enabled: bool = field(default_factory=lambda: _bool(os.environ.get("WISP_SCHEDULER"), True))
    # Tests run a local HTTP server; production keeps SSRF protection on.
    allow_private_egress: bool = field(default_factory=lambda: _bool(os.environ.get("WISP_ALLOW_PRIVATE_EGRESS")))
    max_steps: int = 12
    # Plan-and-Execute for long requests (wisp/planning.py): on. Reflexion-style lessons (wisp/experience.py,
    # also what the look-back retrieves): off for now, it costs an extra model call per run that went wrong;
    # WISP_REFLECTION=1 turns it on.
    plan_execute: bool = field(default_factory=lambda: _bool(os.environ.get("WISP_PLAN_EXECUTE"), True))
    # Deferred tools (wisp/middleware/deferred_tools.py): rarely used tool schemas load on demand via tool_search.
    defer_tools: bool = field(default_factory=lambda: _bool(os.environ.get("WISP_DEFER_TOOLS"), True))
    reflection: bool = field(default_factory=lambda: _bool(os.environ.get("WISP_REFLECTION"), False))
    # The look-back checking the pros and cons of what a chat settled on with web_search: off for now (tokens).
    lookback_search: bool = field(default_factory=lambda: _bool(os.environ.get("WISP_LOOKBACK_SEARCH"), False))
    # Run background()'s step loop on a LangGraph create_agent graph (wisp/lc/) instead of the native loop.
    # Off until both loops pass the same parity goldens; WISP_LANGGRAPH_LOOP=1 turns it on.
    langgraph_loop: bool = field(default_factory=lambda: _bool(os.environ.get("WISP_LANGGRAPH_LOOP"), False))
    run_now_wait: float = 15.0  # seconds 'Run now' waits before answering 202
    # Extra Host header values to accept (comma separated), e.g. a LAN name if you expose Wisp yourself.
    allowed_hosts: list[str] = field(default_factory=lambda: [h.strip().lower() for h in
                                                              os.environ.get("WISP_ALLOWED_HOSTS", "").split(",")
                                                              if h.strip()])

    def llm_settings(self) -> dict:
        """Resolved endpoint settings for the configured brain: explicit WISP_LLM_* values win over presets."""
        preset = BRAIN_PRESETS.get(self.brain, BRAIN_PRESETS["openai"])
        key = self.llm_api_key or (os.environ.get(preset["key_env"], "") if preset["key_env"] else "")
        if preset["key_env"] and not key:
            raise ValueError(f"WISP_BRAIN={self.brain} needs an API key: set {preset['key_env']} "
                             "(or WISP_LLM_API_KEY) in the environment")
        return {"base_url": self.llm_base_url or preset["base_url"], "model": self.llm_model or preset["model"],
                "api_key": key or "none", "reasoning_replay": preset["reasoning_replay"],
                "context_window": self.llm_context_window or preset.get("context_window", 0)}

    def role_config(self, role: str) -> "Config":
        """Brain settings for one tier; a tier that isn't configured uses the main brain's settings."""
        kind = self.planner if role == "planner" else self.executor
        if not kind:
            return self
        p = f"WISP_{role.upper()}_"
        return Config(data_dir=self.data_dir, brain=kind, llm_base_url=os.environ.get(p + "BASE_URL", ""),
                      llm_model=os.environ.get(p + "MODEL", ""), llm_api_key=os.environ.get(p + "API_KEY", ""),
                      # The main window describes the main brain's model: a tier of another kind keeps its preset.
                      llm_context_window=_int(os.environ.get(p + "CONTEXT_WINDOW"),
                                              self.llm_context_window if kind == self.brain else 0),
                      llm_timeout=self.llm_timeout, planner="", executor="")

    @property
    def db_path(self) -> Path:
        return self.data_dir / "wisp.db"

    @property
    def workspace(self) -> Path:
        return self.data_dir / "workspace"
