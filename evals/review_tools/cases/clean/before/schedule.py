"""When a repeating reminder is due next."""
from datetime import datetime, timedelta


def next_run(repeat: str, last: datetime) -> datetime:
    if repeat == "daily":
        return last + timedelta(days=1)
    if repeat == "weekly":
        return last + timedelta(days=7)
    raise ValueError(f"unknown repeat: {repeat}")


def due(items: list[dict], now: datetime) -> list[dict]:
    out = []
    for item in items:
        if next_run(item["repeat"], item["last"]) <= now:
            out.append(item)
    return out
