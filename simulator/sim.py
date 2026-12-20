"""Fleet simulator: NUM_BUSES buses, one message per second each, over HTTP."""
from __future__ import annotations

import asyncio
import logging
import os
import random
import time
from collections import Counter
from datetime import datetime, timezone

import httpx

from scenarios import Bus, make_bus

log = logging.getLogger("sim")

BACKOFF_START_S = 0.5
BACKOFF_MAX_S = 10.0
SUMMARY_EVERY_S = 10


def describe(resp: httpx.Response) -> str:
    try:
        data = resp.json()
        return str(data.get("result") or data.get("error") or "-")
    except ValueError:
        return "-"


async def post(client: httpx.AsyncClient, url: str, body: str, stats: Counter) -> str:
    """POST until the API answers. Connection errors back off and retry the same body."""
    delay = BACKOFF_START_S
    while True:
        try:
            resp = await client.post(
                url, content=body, headers={"Content-Type": "application/json"}
            )
        except httpx.TransportError as exc:
            log.warning("api unreachable (%s), retry in %.1fs", type(exc).__name__, delay)
            stats[("conn_error", "-")] += 1
            await asyncio.sleep(delay)
            delay = min(delay * 2, BACKOFF_MAX_S)
            continue
        result = describe(resp)
        stats[(resp.status_code, result)] += 1
        return f"{resp.status_code} {result}"


async def run_bus(bus: Bus, client, url: str, stats: Counter, offset_s: float, silent_after_s: float | None):
    await asyncio.sleep(offset_s)
    start = time.monotonic()
    k = 0
    while True:
        if silent_after_s is not None and time.monotonic() - start >= silent_after_s:
            log.info("%s going silent after %ss", bus.device_id, silent_after_s)
            return
        try:
            for send in bus.tick(k, datetime.now(timezone.utc)):
                outcome = await post(client, url, send.body, stats)
                if send.label:
                    log.info("%s %s -> %s", bus.device_id, send.label, outcome)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("%s tick %d failed, continuing", bus.device_id, k)
        k += 1
        # Fixed cadence from start; if we fell behind (API outage), resync to now.
        due = start + k
        now = time.monotonic()
        if due < now:
            start += now - due
            due = now
        await asyncio.sleep(max(0.0, due - now))


async def summarize(stats: Counter):
    while True:
        await asyncio.sleep(SUMMARY_EVERY_S)
        parts = ", ".join(f"{s}/{r}={n}" for (s, r), n in sorted(stats.items(), key=str))
        log.info("summary: %s", parts or "no responses yet")


async def main():
    url = os.environ["INGEST_URL"]
    num = int(os.environ.get("NUM_BUSES", "20"))
    silent_device = os.environ.get("SILENT_DEVICE", "bus-017")
    silent_after = float(os.environ.get("SILENT_AFTER_S", "60"))
    rng = random.Random()
    # A bus sends at most one new seq per second, so starting at the Unix time keeps seq
    # increasing across simulator restarts while the database keeps earlier readings.
    first_seq = int(time.time())
    buses = [make_bus(f"bus-{i:03d}", random.Random(rng.random()), first_seq) for i in range(1, num + 1)]
    stats: Counter = Counter()
    log.info("starting %d buses -> %s (silent: %s after %ss)", num, url, silent_device, silent_after)
    limits = httpx.Limits(max_connections=num, max_keepalive_connections=num)
    async with httpx.AsyncClient(timeout=5.0, limits=limits) as client:
        tasks = [
            run_bus(b, client, url, stats, i / num, silent_after if b.device_id == silent_device else None)
            for i, b in enumerate(buses)
        ]
        await asyncio.gather(summarize(stats), *tasks)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(main())
