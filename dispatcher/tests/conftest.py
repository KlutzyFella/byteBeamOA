import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import psycopg
import pytest

from dispatcher.config import Config

DB_URL = os.environ.get("TEST_DATABASE_URL", "postgresql://fleet:fleet@localhost:55432/fleet")
SECRET = "test-secret"


@pytest.fixture
def db():
    try:
        conn = psycopg.connect(DB_URL, autocommit=True)
    except psycopg.OperationalError:
        pytest.skip("no Postgres at TEST_DATABASE_URL (default localhost:55432)")
    conn.execute("TRUNCATE outbox RESTART IDENTITY")
    yield conn
    conn.close()


class Receiver:
    """Local HTTP server. `script` is a list of statuses; the last one repeats."""

    def __init__(self):
        self.script: list[int] = [200]
        self.requests: list[dict] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                outer.requests.append({"headers": dict(self.headers), "body": body})
                status = outer.script[min(len(outer.requests), len(outer.script)) - 1]
                self.send_response(status)
                self.end_headers()
                self.wfile.write(b'{"result":"accepted"}')

            def log_message(self, *a):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}/webhook"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def keys(self) -> list[str]:
        return [r["headers"]["Idempotency-Key"] for r in self.requests]


@pytest.fixture
def receiver():
    r = Receiver()
    yield r
    r.server.shutdown()


@pytest.fixture
def make_config(receiver):
    def make(**kw) -> Config:
        return Config(database_url=DB_URL, webhook_url=receiver.url, webhook_secret=SECRET,
                      poll_s=0.02, backoff_base_s=0.01, backoff_cap_s=0.05, **kw)
    return make


@pytest.fixture
def add_event(db):
    def add(key: str, event: str = "alert.opened") -> int:
        payload = json.dumps({"event": event, "alert": {"alert_id": 1}})
        return db.execute("INSERT INTO outbox (event_key, payload) VALUES (%s, %s::jsonb) "
                          "RETURNING id", (key, payload)).fetchone()[0]
    return add
