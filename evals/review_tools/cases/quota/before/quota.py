"""How many paid model calls each user may still make today."""
import sqlite3
import time

DAY = 86400


class Quota:
    def __init__(self, conn: sqlite3.Connection, limit: int, now=time.time):
        self.conn, self.limit, self.now = conn, limit, now
        conn.execute("CREATE TABLE IF NOT EXISTS calls (user TEXT NOT NULL, ts REAL NOT NULL, cost REAL NOT NULL)")

    def record(self, user: str, cost: float) -> None:
        self.conn.execute("INSERT INTO calls VALUES (?,?,?)", (user, self.now(), cost))
        self.conn.commit()

    def used(self, user: str) -> int:
        row = self.conn.execute("SELECT COUNT(*) FROM calls WHERE user=? AND ts>?", (user, self.now() - DAY)).fetchone()
        return row[0]

    def allowed(self, user: str) -> bool:
        return self.used(user) < self.limit
