"""Thin HTTP routes."""
import logging
from contextlib import asynccontextmanager
from datetime import datetime

import psycopg
from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from . import db, ingest, queries
from .models import MAX_BODY_BYTES, Reading, Reject, parse
from .stats import stats

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")


@asynccontextmanager
async def lifespan(_: FastAPI):
    db.open_pool()
    yield
    db.close_pool()


app = FastAPI(title="Fleet API", lifespan=lifespan)


def _error(status: int, error: str, detail: str) -> JSONResponse:
    return JSONResponse({"error": error, "detail": detail}, status_code=status)


async def _read_body(request: Request) -> bytes | None:
    """Read the body, giving up once it passes the size cap. None means too large."""
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_BODY_BYTES:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


def _handle_ingest(raw: bytes):
    parsed = parse(raw)
    if isinstance(parsed, Reject):
        ingest.record_reject(parsed, raw)
        return _error(400, parsed.reason, parsed.detail)
    try:
        result = ingest.ingest(parsed)
    except psycopg.DataError as exc:
        reject = Reject("invalid_field", parsed.device_id, str(exc).splitlines()[0][:200])
        ingest.record_reject(reject, raw)
        return _error(400, reject.reason, reject.detail)
    return {"result": result.result, "clock_ok": result.clock_ok}


@app.post("/ingest")
async def post_ingest(request: Request):
    raw = await _read_body(request)
    if raw is None:
        reject = Reject("too_large", None, f"body exceeds {MAX_BODY_BYTES} bytes")
        await run_in_threadpool(ingest.record_reject, reject, b"")
        return _error(400, reject.reason, reject.detail)
    return await run_in_threadpool(_handle_ingest, raw)


@app.get("/devices")
def get_devices():
    return queries.list_devices()


def _parse_time(value: str | None, name: str) -> datetime:
    if not value:
        raise ValueError(f"{name} is required")
    try:
        dt = datetime.fromisoformat(value.replace(" ", "+"))  # an unescaped "+" arrives as " "
    except ValueError:
        raise ValueError(f"{name} is not ISO 8601") from None
    if dt.tzinfo is None:
        raise ValueError(f"{name} needs a timezone")
    return dt


def _parse_limit(value: str | None) -> int:
    if value is None:
        return queries.DEFAULT_LIMIT
    try:
        limit = int(value)
    except ValueError:
        raise ValueError("limit must be an integer") from None
    if not 1 <= limit <= queries.MAX_LIMIT:
        raise ValueError(f"limit must be between 1 and {queries.MAX_LIMIT}")
    return limit


@app.get("/devices/{device_id}/telemetry")
def get_telemetry(device_id: str, request: Request):
    params = request.query_params
    try:
        start = _parse_time(params.get("from"), "from")
        end = _parse_time(params.get("to"), "to")
        limit = _parse_limit(params.get("limit"))
        if start >= end:
            raise ValueError("from must be before to")
    except ValueError as exc:
        return _error(400, "bad_request", str(exc))
    if not queries.device_exists(device_id):
        return _error(404, "not_found", f"unknown device {device_id}")
    return queries.telemetry(device_id, start, end, limit)


@app.get("/alerts")
def get_alerts(status: str | None = None):
    if status not in (None, "open", "closed"):
        return _error(400, "bad_request", "status must be open or closed")
    return queries.list_alerts(status)


@app.get("/stats")
def get_stats():
    return stats.snapshot()


@app.get("/healthz")
def healthz():
    with db.connection() as conn:
        conn.execute("SELECT 1")
    return {"ok": True}
