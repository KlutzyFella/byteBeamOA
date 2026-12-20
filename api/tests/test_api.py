import json
from datetime import UTC, datetime, timedelta

from app import db


def iso(dt):
    return dt.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def reading(seq, temp=40.0, device="bus-001", ts=None, **over):
    body = {"device_id": device, "seq": seq, "ts": iso(ts or datetime.now(UTC)),
            "battery": {"soc": 70.0, "temp_c": temp}, "gps": {"lat": 12.5, "lon": 77.5}}
    body.update(over)
    return body


def send(client, body):
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    return client.post("/ingest", content=raw)


def test_duplicate_is_stored_once(client, sql):
    m = reading(1)
    assert send(client, m).json()["result"] == "stored"
    assert send(client, m).json()["result"] == "duplicate"
    assert sql("SELECT count(*) FROM telemetry")[0][0] == 1
    assert client.get("/stats").json()["duplicate"] == 1


def test_out_of_order_is_stored_but_latest_keeps_newer_ts(client):
    now = datetime.now(UTC)
    send(client, reading(2, temp=44.0, ts=now))
    send(client, reading(1, temp=33.0, ts=now - timedelta(seconds=10)))
    dev = client.get("/devices").json()[0]
    assert dev["battery"]["temp_c"] == 44.0
    hist = client.get("/devices/bus-001/telemetry", params={
        "from": iso(now - timedelta(minutes=1)), "to": iso(now + timedelta(minutes=1))}).json()
    assert [h["seq"] for h in hist] == [1, 2]


def test_wrong_clocks_are_kept_flagged_and_visible_at_received_time(client):
    send(client, reading(1, ts=datetime(1970, 1, 1, tzinfo=UTC)))
    r = send(client, reading(2, ts=datetime.now(UTC) + timedelta(days=1)))
    assert r.status_code == 200 and r.json()["clock_ok"] is False
    now = datetime.now(UTC)
    hist = client.get("/devices/bus-001/telemetry", params={
        "from": iso(now - timedelta(minutes=1)), "to": iso(now + timedelta(minutes=1))}).json()
    assert [(h["seq"], h["clock_ok"]) for h in hist] == [(1, False), (2, False)]
    assert hist[0]["ts"].startswith("1970-01-01")
    assert hist[0]["event_ts"] == hist[0]["received_at"]
    assert client.get("/stats").json()["clock_corrected"] == 2


def test_malformed_and_missing_battery_are_rejected_and_service_keeps_going(client, sql):
    bad = send(client, b"{oops")
    assert bad.status_code == 400 and bad.json()["error"] == "malformed_json"
    m = reading(1)
    del m["battery"]
    assert send(client, m).status_code == 400
    rows = sql("SELECT reason, device_id FROM rejects ORDER BY id")
    assert rows == [("malformed_json", None), ("missing_battery", "bus-001")]
    assert client.get("/stats").json()["rejected"] == {"malformed_json": 1, "missing_battery": 1}
    assert send(client, reading(2)).status_code == 200


def test_oversized_body_is_rejected_too_large(client):
    r = send(client, b"x" * 70_000)
    assert r.status_code == 400 and r.json()["error"] == "too_large"
    assert send(client, reading(1)).status_code == 200


def test_nul_byte_body_is_still_400(client):
    assert send(client, b'{"a":"\x00').status_code == 400


def test_brief_example_over_http_gives_one_alert_and_two_outbox_rows(client, sql):
    for seq, t in enumerate([54, 56, 57, 58, 56, 52, 53], start=1):
        send(client, reading(seq, temp=t))
    open_ = client.get("/alerts?status=open").json()
    assert len(open_) == 1 and open_[0]["max_temp_c"] == 58 and open_[0]["closed_at"] is None
    assert client.get("/alerts?status=closed").json() == []
    send(client, reading(8, temp=49))
    allr = client.get("/alerts").json()
    assert len(allr) == 1 and allr[0]["status"] == "closed" and allr[0]["max_temp_c"] == 58
    assert allr[0]["closed_at"].endswith("Z")
    assert client.get("/alerts?status=open").json() == []
    assert len(client.get("/alerts?status=closed").json()) == 1
    keys = [r[0] for r in sql("SELECT event_key FROM outbox ORDER BY id")]
    assert keys == ["alert-1-opened", "alert-1-closed"]
    payload = sql("SELECT payload FROM outbox ORDER BY id")[1][0]
    assert payload["event"] == "alert.closed" and payload["alert"]["status"] == "closed"


def test_long_heat_is_one_alert(client):
    for seq in range(1, 31):
        send(client, reading(seq, temp=60))
    assert len(client.get("/alerts").json()) == 1


def test_late_hot_reading_does_not_count_toward_streak(client):
    send(client, reading(3, temp=56))
    send(client, reading(4, temp=56))
    send(client, reading(2, temp=56))  # late: would be the third hot reading if counted
    assert client.get("/alerts").json() == []
    send(client, reading(5, temp=56))
    assert len(client.get("/alerts").json()) == 1


def test_device_goes_offline_after_threshold(client, sql):
    send(client, reading(1))
    assert client.get("/devices").json()[0]["status"] == "online"
    sql("UPDATE devices SET last_seen = now() - interval '301 seconds'")
    assert client.get("/devices").json()[0]["status"] == "offline"
    sql("UPDATE devices SET last_seen = now() - interval '299 seconds'")
    assert client.get("/devices").json()[0]["status"] == "online"


def test_devices_shape_and_sorting(client):
    send(client, reading(1, device="bus-002"))
    send(client, reading(1, device="bus-001", gps=None))
    devs = client.get("/devices").json()
    assert [d["device_id"] for d in devs] == ["bus-001", "bus-002"]
    assert devs[0]["gps"] is None
    assert devs[1]["gps"] == {"lat": 12.5, "lon": 77.5}
    assert devs[1]["battery"] == {"soc": 70.0, "temp_c": 40.0}
    assert len(devs[1]["last_seen"]) == len("2026-12-18T10:00:03Z")


def test_telemetry_range_is_half_open_and_ordered(client):
    now = datetime.now(UTC)
    for i in range(3):
        send(client, reading(i + 1, ts=now + timedelta(seconds=i)))
    hist = client.get("/devices/bus-001/telemetry", params={
        "from": iso(now), "to": iso(now + timedelta(seconds=2))}).json()
    assert [h["seq"] for h in hist] == [1, 2]
    assert hist[0]["battery"] == {"soc": 70.0, "temp_c": 40.0}
    assert hist[0]["ts"].endswith("Z") and "." in hist[0]["ts"]


def test_telemetry_limit(client):
    now = datetime.now(UTC)
    for i in range(3):
        send(client, reading(i + 1, ts=now + timedelta(seconds=i)))
    p = {"from": iso(now - timedelta(minutes=1)), "to": iso(now + timedelta(minutes=1))}
    assert len(client.get("/devices/bus-001/telemetry", params={**p, "limit": 2}).json()) == 2
    assert client.get("/devices/bus-001/telemetry", params={**p, "limit": 0}).status_code == 400
    assert client.get("/devices/bus-001/telemetry", params={**p, "limit": 100001}).status_code == 400


def test_telemetry_400_and_404(client):
    send(client, reading(1))
    base = "/devices/bus-001/telemetry"
    assert client.get(base).status_code == 400
    assert client.get(base, params={"from": "nope", "to": "2026-12-18T10:00:00Z"}).status_code == 400
    assert client.get(base, params={"from": "2026-12-18T10:00:00Z", "to": "2026-12-18T10:00:00Z"}).status_code == 400
    assert client.get(base, params={"from": "2026-12-18T10:00:00", "to": "2026-12-18T11:00:00Z"}).status_code == 400
    ok = {"from": "2026-12-18T09:00:00Z", "to": "2026-12-18T10:00:00Z"}
    assert client.get("/devices/bus-999/telemetry", params=ok).status_code == 404
    assert client.get(base, params=ok).json() == []


def test_telemetry_accepts_unescaped_plus_offset(client):
    send(client, reading(1))
    r = client.get("/devices/bus-001/telemetry?from=2026-12-18T09:00:00+00:00&to=2026-12-18T10:00:00+00:00")
    assert r.status_code == 200


def test_alerts_bad_status_is_400(client):
    assert client.get("/alerts?status=weird").status_code == 400


def test_healthz(client):
    assert client.get("/healthz").status_code == 200


def test_reject_write_failure_still_returns_400(client, monkeypatch):
    import psycopg

    class Broken:
        def __enter__(self):
            raise psycopg.OperationalError("down")
        def __exit__(self, *a):
            return False
    monkeypatch.setattr(db, "connection", lambda: Broken())
    r = client.post("/ingest", content=b"{bad")
    assert r.status_code == 400


def test_concurrent_first_messages_for_one_bus(client, sql):
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(8) as ex:
        codes = list(ex.map(lambda i: send(client, reading(i, temp=60)).status_code, range(1, 9)))
    assert codes == [200] * 8
    assert sql("SELECT count(*) FROM devices")[0][0] == 1
    assert len(client.get("/alerts").json()) == 1


def test_reading_without_gps_keeps_last_known_position(client):
    now = datetime.now(UTC)
    send(client, reading(1, ts=now - timedelta(seconds=1)))
    send(client, reading(2, temp=41.0, ts=now, gps=None))
    dev = client.get("/devices").json()[0]
    assert dev["battery"]["temp_c"] == 41.0
    assert dev["gps"] == {"lat": 12.5, "lon": 77.5}


def test_duplicate_still_proves_the_bus_is_alive(client, sql):
    m = reading(1)
    send(client, m)
    sql("UPDATE devices SET last_seen = now() - interval '10 minutes'")
    assert client.get("/devices").json()[0]["status"] == "offline"
    assert send(client, m).json()["result"] == "duplicate"
    assert client.get("/devices").json()[0]["status"] == "online"


def test_value_the_database_rejects_is_a_counted_400(client, sql):
    resp = send(client, reading(1, temp=1e-50))
    assert resp.status_code == 400 and resp.json()["error"] == "invalid_field"
    assert sql("SELECT reason FROM rejects") == [("invalid_field",)]
    assert send(client, reading(2)).json()["result"] == "stored"
