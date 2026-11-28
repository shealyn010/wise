"""Time source. Everything that reads "now" goes through a Clock so tests and evals can fast-forward.

The clock lives on the DB (`db.clock`): nearly every component already holds the DB, so swapping in a
SimClock moves scheduler due-times, grant expiry, card validity, prompt dates and timestamps together.
"""
from __future__ import annotations

import time
from datetime import datetime


class Clock:
    def now(self) -> float:  # pragma: no cover - interface
        raise NotImplementedError

    def dt(self) -> datetime:
        """Local wall-clock datetime for 'now'."""
        return datetime.fromtimestamp(self.now())


class RealClock(Clock):
    def now(self) -> float:
        return time.time()


class SimClock(Clock):
    """A frozen clock that only moves when told to."""

    def __init__(self, start: float | None = None):
        self._t = time.time() if start is None else float(start)

    def now(self) -> float:
        return self._t

    def set(self, t: float) -> None:
        self._t = float(t)

    def advance(self, seconds: float = 0, *, minutes: float = 0, hours: float = 0, days: float = 0) -> float:
        delta = seconds + minutes * 60 + hours * 3600 + days * 86400
        if delta < 0:
            raise ValueError("a clock never runs backwards")
        self._t += delta
        return self._t
