"""Read endpoints' SQL and row shaping."""
from datetime import datetime

from . import db
from .timefmt import iso_ms, iso_s

MAX_LIMIT = 100_000
DEFAULT_LIMIT = 10_000


def _gps(lat, lon):
    return None if lat is None or lon is None else {"lat": lat, "lon": lon}


def list_devices() -> list[dict]:
    with db.connection() as conn:
        rows = conn.execute(
            """SELECT device_id, last_seen, soc, temp_c, lat, lon,
                      (now() - last_seen < make_interval(secs => %s)) AS online
               FROM devices ORDER BY device_id""",
            (db.offline_after_s(),),
        ).fetchall()
    return [
        {"device_id": d, "last_seen": iso_s(seen), "status": "online" if online else "offline",
         "battery": {"soc": soc, "temp_c": t}, "gps": _gps(lat, lon)}
        for d, seen, soc, t, lat, lon, online in rows
    ]


def device_exists(device_id: str) -> bool:
    with db.connection() as conn:
        return conn.execute("SELECT 1 FROM devices WHERE device_id = %s", (device_id,)).fetchone() is not None


def telemetry(device_id: str, start: datetime, end: datetime, limit: int) -> list[dict]:
    with db.connection() as conn:
        rows = conn.execute(
            """SELECT seq, ts, event_ts, received_at, clock_ok, soc, temp_c, lat, lon
               FROM telemetry
               WHERE device_id = %s AND event_ts >= %s AND event_ts < %s
               ORDER BY event_ts, seq LIMIT %s""",
            (device_id, start, end, limit),
        ).fetchall()
    return [
        {"seq": seq, "ts": iso_ms(ts), "event_ts": iso_ms(ev), "received_at": iso_ms(rx),
         "clock_ok": ok, "battery": {"soc": soc, "temp_c": t}, "gps": _gps(lat, lon)}
        for seq, ts, ev, rx, ok, soc, t, lat, lon in rows
    ]


def list_alerts(status: str | None) -> list[dict]:
    where, params = ("WHERE status = %s", (status,)) if status else ("", ())
    with db.connection() as conn:
        rows = conn.execute(
            f"""SELECT alert_id, device_id, status, opened_at, closed_at, max_temp_c
                FROM alerts {where} ORDER BY opened_at DESC, alert_id DESC""",
            params,
        ).fetchall()
    return [
        {"alert_id": i, "device_id": d, "status": s, "opened_at": iso_s(o),
         "closed_at": iso_s(c), "max_temp_c": m}
        for i, d, s, o, c, m in rows
    ]
