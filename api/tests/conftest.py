import os

import pytest
from fastapi.testclient import TestClient

from app import db
from app.main import app
from app.stats import stats

if "DATABASE_URL" not in os.environ:
    pytest.exit("DATABASE_URL must point at a Postgres with db/schema.sql applied", returncode=2)

TABLES = "telemetry, devices, alerts, rejects, outbox"


@pytest.fixture
def client():
    with TestClient(app) as c:
        with db.connection() as conn:
            conn.execute(f"TRUNCATE {TABLES} RESTART IDENTITY")
        stats.reset()
        yield c


@pytest.fixture
def sql():
    def run(query, params=()):
        with db.connection() as conn:
            cur = conn.execute(query, params)
            return cur.fetchall() if cur.description else None
    return run
