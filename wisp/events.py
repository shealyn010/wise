"""Tiny in-process pub/sub used to push live updates to the browser over SSE."""
from __future__ import annotations

import asyncio
from typing import Any


class EventBus:
    def __init__(self) -> None:
        self._subs: set[asyncio.Queue] = set()
        self.history: list[dict[str, Any]] = []  # last events, handy for tests

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=500)
        self._subs.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subs.discard(q)

    def publish(self, type_: str, **data: Any) -> None:
        event = {"type": type_, **data}
        self.history.append(event)
        del self.history[:-200]
        for q in list(self._subs):
            try:
                q.put_nowait(event)
            except asyncio.QueueFull:  # slow client: drop it rather than block the agent
                self._subs.discard(q)
