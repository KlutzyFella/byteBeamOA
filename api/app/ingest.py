"""One transaction per message: dedupe, latest state, alert state machine, outbox."""
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

import psycopg
from psycopg.types.json import Jsonb

from . import alerts, clock, db
from .models import Reading, Reject
from .stats import stats
from .timefmt import iso_s

log = logging.getLogger("fleet.ingest")
REJECT_BODY_MAX_BYTES = 4096


@dataclass(frozen=True)
class IngestResult:
    result: Literal["stored", "duplicate"]
    clock_ok: bool


def ingest(reading: Reading, received_at: datetime | None = None) -> IngestResult:
    received_at = received_at or datetime.now(UTC)
    event_ts, clock_ok = clock.classify(reading.ts, received_at)
    with db.connection() as conn:
        if not _insert_telemetry(conn, reading, event_ts, received_at, clock_ok):
            conn.execute(
                "UPDATE devices SET last_seen = greatest(last_seen, %s) WHERE device_id = %s",
                (received_at, reading.device_id),
            )
            stats.inc("duplicate")
            return IngestResult("duplicate", clock_ok)
        _upsert_latest(conn, reading, event_ts, received_at)
        _run_alert_rule(conn, reading, event_ts)
    stats.inc("accepted")
    if not clock_ok:
        stats.inc("clock_corrected")
        log.warning("clock_corrected device=%s ts=%s", reading.device_id, reading.ts.isoformat())
    return IngestResult("stored", clock_ok)


def _insert_telemetry(conn, r: Reading, event_ts, received_at, clock_ok) -> bool:
    row = conn.execute(
        """INSERT INTO telemetry
             (device_id, seq, ts, event_ts, received_at, clock_ok, soc, temp_c, lat, lon)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
           ON CONFLICT (device_id, seq) DO NOTHING
           RETURNING 1""",
        (r.device_id, r.seq, r.ts, event_ts, received_at, clock_ok,
         r.battery.soc, r.battery.temp_c,
         r.gps.lat if r.gps else None, r.gps.lon if r.gps else None),
    ).fetchone()
    return row is not None


def _upsert_latest(conn, r: Reading, event_ts, received_at) -> None:
    lat = r.gps.lat if r.gps else None
    lon = r.gps.lon if r.gps else None
    conn.execute(
        """INSERT INTO devices (device_id, last_seen, latest_event_ts, soc, temp_c, lat, lon)
           VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (device_id) DO NOTHING""",
        (r.device_id, received_at, event_ts, r.battery.soc, r.battery.temp_c, lat, lon),
    )
    # Row lock serializes all ingest for this bus.
    conn.execute("SELECT 1 FROM devices WHERE device_id = %s FOR UPDATE", (r.device_id,))
    conn.execute(
        """UPDATE devices SET
             last_seen = greatest(last_seen, %(rx)s),
             soc  = CASE WHEN %(ev)s > latest_event_ts THEN %(soc)s  ELSE soc  END,
             temp_c = CASE WHEN %(ev)s > latest_event_ts THEN %(t)s  ELSE temp_c END,
             lat  = CASE WHEN %(ev)s > latest_event_ts AND %(lat)s::double precision IS NOT NULL THEN %(lat)s ELSE lat END,
             lon  = CASE WHEN %(ev)s > latest_event_ts AND %(lat)s::double precision IS NOT NULL THEN %(lon)s ELSE lon END,
             latest_event_ts = greatest(latest_event_ts, %(ev)s)
           WHERE device_id = %(id)s""",
        {"rx": received_at, "ev": event_ts, "soc": r.battery.soc, "t": r.battery.temp_c,
         "lat": lat, "lon": lon, "id": r.device_id},
    )


def _run_alert_rule(conn, r: Reading, event_ts) -> None:
    dev = conn.execute(
        "SELECT hot_streak, last_alert_seq FROM devices WHERE device_id = %s", (r.device_id,)
    ).fetchone()
    streak, last_seq = dev
    if r.seq <= last_seq:
        return  # late reading: the streak is already past it
    open_row = conn.execute(
        "SELECT alert_id, max_temp_c FROM alerts WHERE device_id = %s AND status = 'open'",
        (r.device_id,),
    ).fetchone()
    state: alerts.AlertState = (
        alerts.Alerting(open_row[1]) if open_row else alerts.Normal(streak)
    )
    new_state, effect = alerts.step(state, r.battery.temp_c)
    _apply(conn, r.device_id, event_ts, effect, open_row[0] if open_row else None)
    new_streak = new_state.streak if isinstance(new_state, alerts.Normal) else 0
    conn.execute(
        "UPDATE devices SET hot_streak = %s, last_alert_seq = %s WHERE device_id = %s",
        (new_streak, r.seq, r.device_id),
    )


def _apply(conn, device_id: str, event_ts, effect: alerts.Effect, open_alert_id: int | None) -> None:
    match effect:
        case None:
            return
        case alerts.OpenAlert(temp_c):
            row = conn.execute(
                """INSERT INTO alerts (device_id, status, opened_at, max_temp_c)
                   VALUES (%s,'open',%s,%s)
                   RETURNING alert_id, device_id, status, opened_at, closed_at, max_temp_c""",
                (device_id, event_ts, temp_c),
            ).fetchone()
            _outbox(conn, row, "opened")
        case alerts.RaiseMax(temp_c):
            conn.execute("UPDATE alerts SET max_temp_c = %s WHERE alert_id = %s", (temp_c, open_alert_id))
        case alerts.CloseAlert():
            row = conn.execute(
                """UPDATE alerts SET status = 'closed', closed_at = %s WHERE alert_id = %s
                   RETURNING alert_id, device_id, status, opened_at, closed_at, max_temp_c""",
                (event_ts, open_alert_id),
            ).fetchone()
            _outbox(conn, row, "closed")


def _outbox(conn, row, kind: str) -> None:
    alert_id, device_id, status, opened_at, closed_at, max_temp_c = row
    payload = {
        "event": f"alert.{kind}",
        "alert": {
            "alert_id": alert_id, "device_id": device_id, "status": status,
            "opened_at": iso_s(opened_at), "closed_at": iso_s(closed_at),
            "max_temp_c": max_temp_c,
        },
    }
    conn.execute(
        "INSERT INTO outbox (event_key, payload) VALUES (%s,%s)",
        (f"alert-{alert_id}-{kind}", Jsonb(payload)),
    )
    log.info("alert_%s alert_id=%s device=%s max_temp_c=%s", kind, alert_id, device_id, max_temp_c)


def record_reject(reject: Reject, raw: bytes) -> None:
    stats.reject(reject.reason)
    log.warning("reject reason=%s device=%s", reject.reason, reject.device_id)
    body = raw[:REJECT_BODY_MAX_BYTES].decode("utf-8", errors="replace").replace("\x00", "\ufffd")
    try:
        with db.connection() as conn:
            conn.execute(
                "INSERT INTO rejects (received_at, reason, device_id, body) VALUES (%s,%s,%s,%s)",
                (datetime.now(UTC), reject.reason, reject.device_id, body),
            )
    except psycopg.Error:
        log.exception("could not persist reject reason=%s device=%s", reject.reason, reject.device_id)
