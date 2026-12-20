import json
from datetime import UTC, datetime, timedelta

import pytest

from app.clock import classify
from app.models import MAX_BODY_BYTES, Reading, Reject, parse

NOW = datetime(2026, 12, 18, 10, 0, tzinfo=UTC)


@pytest.mark.parametrize("delta,ok", [
    (timedelta(0), True),
    (timedelta(minutes=5), True),
    (timedelta(minutes=5, seconds=1), False),
    (-timedelta(days=7), True),
    (-timedelta(days=7, seconds=1), False),
    (timedelta(days=1), False),
])
def test_classify_boundaries(delta, ok):
    event_ts, clock_ok = classify(NOW + delta, NOW)
    assert clock_ok is ok
    assert event_ts == (NOW + delta if ok else NOW)


def test_classify_1970():
    assert classify(datetime(1970, 1, 1, tzinfo=UTC), NOW) == (NOW, False)


def msg(**over):
    base = {"device_id": "bus-017", "seq": 1, "ts": "2026-12-18T10:00:03.250Z",
            "battery": {"soc": 71.5, "temp_c": 43.2}, "gps": {"lat": 12.97, "lon": 77.59}}
    base.update(over)
    return json.dumps({k: v for k, v in base.items() if v is not ...}).encode()


def test_valid_message_parses():
    r = parse(msg())
    assert isinstance(r, Reading)
    assert r.battery.temp_c == 43.2 and r.gps.lon == 77.59


def test_gps_is_optional():
    r = parse(msg(gps=...))
    assert isinstance(r, Reading) and r.gps is None


@pytest.mark.parametrize("raw,reason", [
    (b"{not json", "malformed_json"),
    (b"[1,2]", "malformed_json"),
    (b"\xff\xfe", "malformed_json"),
    (msg(battery=...), "missing_battery"),
    (msg(battery=None), "missing_battery"),
    (b"x" * (MAX_BODY_BYTES + 1), "too_large"),
    (msg(device_id=""), "invalid_field"),
    (msg(device_id="a b"), "invalid_field"),
    (msg(device_id="a" * 65), "invalid_field"),
    (msg(seq=-1), "invalid_field"),
    (msg(seq="1"), "invalid_field"),
    (msg(seq=True), "invalid_field"),
    (msg(ts="2026-12-18T10:00:03"), "invalid_field"),
    (msg(ts="yesterday"), "invalid_field"),
    (msg(ts=1766052003), "invalid_field"),
    (msg(battery={"soc": 101, "temp_c": 40}), "invalid_field"),
    (msg(battery={"soc": 50}), "invalid_field"),
    (msg(battery={"soc": 50, "temp_c": "hot"}), "invalid_field"),
    (b'{"device_id":"a","seq":1,"ts":"2026-12-18T10:00:00Z","battery":{"soc":5,"temp_c":NaN}}',
     "invalid_field"),
    (msg(gps={"lat": 91, "lon": 0}), "invalid_field"),
    (msg(gps={"lat": 0, "lon": -181}), "invalid_field"),
])
def test_reject_reasons(raw, reason):
    r = parse(raw)
    assert isinstance(r, Reject) and r.reason == reason


def test_reject_keeps_device_id_when_readable():
    assert parse(msg(battery=...)).device_id == "bus-017"
    assert parse(b'{"device_id":"bus-9","seq":').device_id == "bus-9"
    assert parse(b"[1]").device_id is None


@pytest.mark.parametrize("over", [
    {"ts": "9999-12-31T23:59:59-05:00"},
    {"ts": "0001-01-01T00:00:00+05:00"},
    {"seq": 2**63},
    {"battery": {"soc": 50.0, "temp_c": 1e39}},
    {"battery": {"soc": 50.0, "temp_c": -273.5}},
])
def test_values_the_database_cannot_hold_are_rejected(over):
    r = parse(msg(**over))
    assert isinstance(r, Reject) and r.reason == "invalid_field"
