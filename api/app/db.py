"""Connection pool owned by the app lifespan."""
import os
from contextlib import contextmanager
from typing import Iterator

import psycopg
from psycopg_pool import ConnectionPool

DEFAULT_OFFLINE_AFTER_S = 300

_pool: ConnectionPool | None = None


def offline_after_s() -> int:
    return int(os.environ.get("OFFLINE_AFTER_S", DEFAULT_OFFLINE_AFTER_S))


def open_pool() -> None:
    global _pool
    _pool = ConnectionPool(os.environ["DATABASE_URL"], min_size=2, max_size=10, open=False)
    _pool.open(wait=True, timeout=30)


def close_pool() -> None:
    global _pool
    if _pool is not None:
        _pool.close()
        _pool = None


@contextmanager
def connection() -> Iterator[psycopg.Connection]:
    """One transaction: commits on clean exit, rolls back on error."""
    assert _pool is not None, "pool not open"
    with _pool.connection() as conn:
        yield conn
