"""Time source. Everything that reads "now" goes through a Clock so tests and evals can fast-forward.

The clock lives on the DB (`db.clock`): nearly every component already holds the DB, so swapping in a
SimClock moves scheduler due-times, grant expiry, card validity, prompt dates and timestamps together.
"""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone, tzinfo

# Zones usable without the tzdata package (Windows Python has no time-zone database): fixed offsets, no DST.
FIXED_ZONES = {
    "Asia/Shanghai": 480, "Asia/Hong_Kong": 480, "Asia/Taipei": 480, "Asia/Singapore": 480, "Asia/Macau": 480,
    "Asia/Tokyo": 540, "Asia/Seoul": 540, "Asia/Kolkata": 330, "Asia/Dubai": 240, "UTC": 0,
}
ZONE_CHOICES = ["Asia/Shanghai", "Asia/Hong_Kong", "Asia/Taipei", "Asia/Singapore", "Asia/Tokyo", "Asia/Seoul",
                "Asia/Kolkata", "Asia/Dubai", "Europe/London", "Europe/Paris", "America/New_York",
                "America/Los_Angeles", "UTC"]


def resolve_tz(name: str | None) -> tzinfo | None:
    """'' = the computer's own time zone (None). Raises ValueError for a zone this machine can't resolve."""
    if not name:
        return None
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name)
    except Exception:
        if name in FIXED_ZONES:
            return timezone(timedelta(minutes=FIXED_ZONES[name]), name)
        raise ValueError(f"unknown time zone {name!r}") from None


def available_zones() -> list[str]:
    """The choices offered in Settings that this machine can actually resolve."""
    out = []
    for z in ZONE_CHOICES:
        try:
            resolve_tz(z)
            out.append(z)
        except ValueError:
            pass
    return out


class Clock:
    tz: tzinfo | None = None  # the user's time zone (Settings); None = the computer's

    def now(self) -> float:  # pragma: no cover - interface
        raise NotImplementedError

    def local(self, ts: float) -> datetime:
        """Naive wall-clock datetime of a timestamp in the user's time zone."""
        return datetime.fromtimestamp(ts, self.tz).replace(tzinfo=None) if self.tz else datetime.fromtimestamp(ts)

    def dt(self) -> datetime:
        """Local wall-clock datetime for 'now' (in the user's time zone)."""
        return self.local(self.now())

    def short_stamp(self, ts: float) -> str:
        local = self.local(ts)
        return local.strftime("%H:%M" if local.date() == self.dt().date() else "%Y-%m-%d %H:%M")

    def stamp(self, local: datetime) -> float:
        """Timestamp of a naive wall-clock datetime in the user's time zone (the inverse of local())."""
        return local.replace(tzinfo=self.tz).timestamp() if self.tz and local.tzinfo is None else local.timestamp()

    def zone_label(self) -> str:
        """E.g. 'Asia/Shanghai, UTC+8' (for the model's 'Now:' line)."""
        aware = datetime.fromtimestamp(self.now(), self.tz) if self.tz else datetime.fromtimestamp(self.now()).astimezone()
        mins = int((aware.utcoffset() or timedelta(0)).total_seconds() // 60)
        utc = f"UTC{'+' if mins >= 0 else '-'}{abs(mins) // 60}" + (f":{abs(mins) % 60:02d}" if mins % 60 else "")
        name = getattr(self.tz, "key", None) or (str(self.tz) if self.tz else "computer time")
        return f"{name}, {utc}"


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
