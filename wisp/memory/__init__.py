"""Long-term memory about the user (docs/learning-memory.md, docs/handoff-memory.md).

- store.py  the only access to the memories tables; namespaced; every change an event; user.md is a view.
- gate.py   models propose, code decides: provenance, grounding in the user's own words, no permissions.
- text.py   character-level helpers (Chinese has no spaces).
- recall.py   what goes in front of the model: profile + hybrid recall (content / search words / conversation, RRF).
- consolidate.py nightly: dedupe and decay; a model pass proposes updates and search words, code decides.
"""
from .gate import Verdict, decide
from .store import DEFAULT_NS, MemoryStore

__all__ = ["DEFAULT_NS", "MemoryStore", "Verdict", "decide"]
