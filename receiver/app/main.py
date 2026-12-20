import json
import logging
import os
import time

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .store import Store
from .verify import VerificationError, verify

log = logging.getLogger("receiver")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")


def _err(status: int, code: str) -> JSONResponse:
    return JSONResponse({"error": code}, status_code=status)


def create_app() -> FastAPI:
    secret = os.environ.get("WEBHOOK_SECRET", "")
    if not secret:
        raise RuntimeError("WEBHOOK_SECRET is required and must be non-empty")
    tolerance = int(os.environ.get("TOLERANCE_S", "300"))
    store = Store(os.environ.get("DB_PATH", "/data/receiver.db"))
    app = FastAPI(title="webhook receiver")

    @app.post("/webhook")
    async def webhook(request: Request):
        body = await request.body()
        ts = request.headers.get("x-fleet-timestamp")
        sig = request.headers.get("x-fleet-signature")
        key = request.headers.get("idempotency-key")
        if not (ts and sig and key) or not ts.lstrip("-").isdigit() or not sig.startswith("sha256="):
            log.info("result=bad_request key=%s", key)
            return _err(400, "bad_request")
        try:
            verify(secret, ts, sig, body, time.time(), tolerance)
        except VerificationError as e:
            log.info("result=%s key=%s", e.code, key)
            return _err(401, e.code)
        event, device_id = "unknown", None
        try:
            payload = json.loads(body)
            event = payload.get("event", "unknown")
            device_id = (payload.get("alert") or {}).get("device_id")
        except (ValueError, AttributeError):
            pass
        result = "accepted" if store.insert(key, event) else "duplicate"
        log.info("result=%s key=%s event=%s device_id=%s", result, key, event, device_id)
        return {"result": result}

    @app.get("/events")
    def events():
        return store.list()

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    return app


def __getattr__(name):
    # `uvicorn app.main:app` builds the app on first access, so importing this
    # module in tests does not require WEBHOOK_SECRET.
    if name == "app":
        return create_app()
    raise AttributeError(name)
