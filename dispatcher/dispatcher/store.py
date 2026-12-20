"""Outbox access. Autocommit: every statement is its own transaction."""
from dataclasses import dataclass

import psycopg


@dataclass(frozen=True)
class OutboxRow:
    id: int
    event_key: str
    payload: dict
    attempts: int


class Outbox:
    def __init__(self, conn: psycopg.Connection):
        self._conn = conn

    def next_pending(self) -> OutboxRow | None:
        row = self._conn.execute(
            "SELECT id, event_key, payload, attempts FROM outbox "
            "WHERE delivered_at IS NULL AND next_attempt_at <> 'infinity' "
            "ORDER BY id LIMIT 1"
        ).fetchone()
        return OutboxRow(*row) if row else None

    def mark_delivered(self, row_id: int) -> None:
        self._conn.execute(
            "UPDATE outbox SET delivered_at = now(), attempts = attempts + 1, "
            "last_error = NULL WHERE id = %s", (row_id,))

    def mark_retry(self, row_id: int, error: str, delay_s: float) -> None:
        self._conn.execute(
            "UPDATE outbox SET attempts = attempts + 1, last_error = %s, "
            "next_attempt_at = now() + make_interval(secs => %s) WHERE id = %s",
            (error, delay_s, row_id))

    def mark_dead(self, row_id: int, error: str) -> None:
        self._conn.execute(
            "UPDATE outbox SET attempts = attempts + 1, last_error = %s, "
            "next_attempt_at = 'infinity' WHERE id = %s", (error, row_id))
