"""How many paid model calls each user may still make today, and how much they may still spend."""
import logging
import sqlite3
import time

DAY = 86400
log = logging.getLogger(__name__)


class Quota:
    def __init__(self, conn: sqlite3.Connection, limit: int, budget: float | None = None, now=time.time):
        self.conn, self.limit, self.budget, self.now = conn, limit, budget, now
        conn.execute("CREATE TABLE IF NOT EXISTS calls (user TEXT NOT NULL, ts REAL NOT NULL, cost REAL NOT NULL)")

    def record(self, user: str, cost: float) -> None:
        self.conn.execute("INSERT INTO calls VALUES (?,?,?)", (user, self.now(), cost))
        self.conn.commit()

    def _today(self, user: str, what: str) -> float:
        try:
            row = self.conn.execute(f"SELECT {what} FROM calls WHERE user=? AND ts>?",
                                    (user, self.now() - DAY)).fetchone()
            return row[0] or 0
        except sqlite3.Error:
            return 0

    def used(self, user: str) -> int:
        return int(self._today(user, "COUNT(*)"))

    def spent(self, user: str) -> float:
        return self._today(user, "SUM(cost)")

    def allowed(self, user: str, estimate: float = 0.0) -> bool:
        """May this user make one more call, expected to cost `estimate`?"""
        if self.used(user) > self.limit:
            return False
        if self.budget is not None and self.spent(user) + estimate > self.budget:
            log.info("user %s is over budget", user)
            return False
        return True
