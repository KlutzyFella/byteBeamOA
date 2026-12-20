"""Thin I/O loop: one sequential sender, strict FIFO by outbox id."""
import json
import logging
import threading
import time

import httpx
import psycopg

from .config import Config
from .core import backoff, classify, sign
from .store import Outbox, OutboxRow

log = logging.getLogger("dispatcher")


class Dispatcher:
    def __init__(self, cfg: Config, stop: threading.Event | None = None):
        self.cfg = cfg
        self.stop = stop or threading.Event()
        self._http = httpx.Client(timeout=cfg.http_timeout_s)
        self._conn: psycopg.Connection | None = None
        self._failing_id: int | None = None
        self._failures = 0

    def run(self) -> None:
        log.info("dispatcher started, webhook=%s", self.cfg.webhook_url)
        while not self.stop.is_set():
            try:
                if not self.step():
                    self.stop.wait(self.cfg.poll_s)
            except psycopg.Error as e:
                log.warning("db error, reconnecting: %s", e)
                self._drop_conn()
                self._connect_with_backoff()
            except Exception:
                log.exception("unexpected error, continuing")
                self.stop.wait(self.cfg.poll_s)
        self.close()

    def close(self) -> None:
        self._drop_conn()
        self._http.close()

    def step(self) -> bool:
        """Attempt the oldest pending row once. Returns False if nothing was pending."""
        row = Outbox(self._connection()).next_pending()
        if row is None:
            return False
        self._attempt(row)
        return True

    def _attempt(self, row: OutboxRow) -> None:
        outbox = Outbox(self._connection())
        n = row.attempts + 1
        status, error, text = self._send(row)
        outcome = "retry" if status is None else classify(status)
        if outcome == "delivered":
            outbox.mark_delivered(row.id)
            self._failures = 0
            log.info("delivered %s attempt=%d status=%d result=%s",
                     row.event_key, n, status, _result(text))
        elif outcome == "permanent":
            outbox.mark_dead(row.id, f"permanent {status} {text[:200]}")
            self._failures = 0
            log.error("dead-letter %s attempt=%d status=%d body=%s",
                      row.event_key, n, status, text[:200])
        else:
            if self._failing_id != row.id:
                self._failing_id, self._failures = row.id, 0
            error = error or f"http {status}"
            delay = backoff(self._failures, self.cfg.backoff_base_s, self.cfg.backoff_cap_s)
            self._failures += 1
            outbox.mark_retry(row.id, error, delay)
            log.warning("retry %s attempt=%d in %.1fs: %s", row.event_key, n, delay, error)
            self.stop.wait(delay)

    def _send(self, row: OutboxRow) -> tuple[int | None, str | None, str]:
        body = json.dumps(row.payload, separators=(",", ":")).encode()
        ts = str(int(time.time()))
        headers = {
            "Content-Type": "application/json",
            "X-Fleet-Timestamp": ts,
            "X-Fleet-Signature": sign(self.cfg.webhook_secret, ts, row.event_key, body),
            "Idempotency-Key": row.event_key,
        }
        try:
            r = self._http.post(self.cfg.webhook_url, content=body, headers=headers)
        except httpx.HTTPError as e:
            return None, type(e).__name__, ""
        return r.status_code, None, r.text

    def _connection(self) -> psycopg.Connection:
        if self._conn is None or self._conn.closed:
            self._connect_with_backoff()
        return self._conn

    def _connect_with_backoff(self) -> None:
        failures = 0
        while not self.stop.is_set():
            try:
                self._conn = psycopg.connect(self.cfg.database_url, autocommit=True)
                return
            except psycopg.Error as e:
                delay = backoff(failures, self.cfg.backoff_base_s, self.cfg.backoff_cap_s)
                failures += 1
                log.warning("db connect failed, retrying in %.1fs: %s", delay, e)
                self.stop.wait(delay)
        raise psycopg.OperationalError("stopped while connecting")

    def _drop_conn(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except psycopg.Error:
                pass
            self._conn = None


def _result(text: str) -> str:
    try:
        value = json.loads(text).get("result")
        return str(value) if value else "ok"
    except (ValueError, AttributeError):
        return "ok"
