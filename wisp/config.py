"""Runtime configuration, read from environment variables (all optional)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _bool(v: str | None, default: bool = False) -> bool:
    if v is None:
        return default
    return v.strip().lower() in {"1", "true", "yes", "on"}


@dataclass
class Config:
    data_dir: Path = field(default_factory=lambda: Path(os.environ.get("WISP_DATA_DIR", "data")))
    # "demo" = deterministic offline brain; "openai" = any OpenAI-compatible endpoint
    # (local llama-server running Qwen, DeepSeek, OpenAI, ...).
    brain: str = field(default_factory=lambda: os.environ.get("WISP_BRAIN", "demo"))
    llm_base_url: str = field(default_factory=lambda: os.environ.get("WISP_LLM_BASE_URL", "http://127.0.0.1:8080/v1"))
    llm_model: str = field(default_factory=lambda: os.environ.get("WISP_LLM_MODEL", "local"))
    llm_api_key: str = field(default_factory=lambda: os.environ.get("WISP_LLM_API_KEY", "none"))
    llm_timeout: float = field(default_factory=lambda: float(os.environ.get("WISP_LLM_TIMEOUT", "300")))
    scheduler_tick: float = field(default_factory=lambda: float(os.environ.get("WISP_TICK_SECONDS", "10")))
    scheduler_enabled: bool = field(default_factory=lambda: _bool(os.environ.get("WISP_SCHEDULER"), True))
    # Tests run a local HTTP server; production keeps SSRF protection on.
    allow_private_egress: bool = field(default_factory=lambda: _bool(os.environ.get("WISP_ALLOW_PRIVATE_EGRESS")))
    max_steps: int = 12
    run_now_wait: float = 15.0  # seconds 'Run now' waits before answering 202
    # Extra Host header values to accept (comma separated), e.g. a LAN name if you expose Wisp yourself.
    allowed_hosts: list[str] = field(default_factory=lambda: [h.strip().lower() for h in
                                                              os.environ.get("WISP_ALLOWED_HOSTS", "").split(",")
                                                              if h.strip()])

    @property
    def db_path(self) -> Path:
        return self.data_dir / "wisp.db"

    @property
    def workspace(self) -> Path:
        return self.data_dir / "workspace"
