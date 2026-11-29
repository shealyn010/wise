"""The few chat messages Wisp's own code writes (not the model) follow the profile language when posted.
Interface text in the browser is translated by web/i18n.js instead."""
from __future__ import annotations


def is_zh(db) -> bool:
    return (db.profile() or {}).get("language") == "zh"


def say(db, en: str, zh: str) -> str:
    return zh if is_zh(db) else en
