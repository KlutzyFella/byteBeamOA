import sqlite3
from datetime import datetime, timezone


class Store:
    def __init__(self, path: str):
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS events ("
            "key TEXT PRIMARY KEY, event TEXT NOT NULL, received_at TEXT NOT NULL)"
        )

    def insert(self, key: str, event: str) -> bool:
        """True if newly stored, False if the key already existed (atomic)."""
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        cur = self._conn.execute(
            "INSERT INTO events (key, event, received_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO NOTHING",
            (key, event, now),
        )
        return cur.rowcount == 1

    def list(self) -> list[dict]:
        rows = self._conn.execute(
            "SELECT key, event, received_at FROM events ORDER BY received_at, rowid"
        ).fetchall()
        return [{"key": k, "event": e, "received_at": r} for k, e, r in rows]

    def close(self) -> None:
        self._conn.close()
