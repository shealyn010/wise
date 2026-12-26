"""When a repeating reminder is due next."""
from datetime import datetime, timedelta

EVERY = {"daily": timedelta(days=1), "weekly": timedelta(days=7), "biweekly": timedelta(days=14)}


def next_run(repeat: str, last: datetime) -> datetime:
    if repeat not in EVERY:
        raise ValueError(f"unknown repeat: {repeat}")
    return last + EVERY[repeat]


def due(items: list[dict], now: datetime) -> list[dict]:
    return [item for item in items if next_run(item["repeat"], item["last"]) <= now]
