import json
import time

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.verify import sign

SECRET = "test-secret"
BODY = json.dumps({"event": "alert.opened",
                   "alert": {"alert_id": 7, "device_id": "bus-003"}}).encode()


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("WEBHOOK_SECRET", SECRET)
    monkeypatch.setenv("DB_PATH", str(tmp_path / "r.db"))


def post(client, body=BODY, key="alert-7-opened", secret=SECRET, age=0, headers=None):
    ts = str(int(time.time()) - age)
    h = {"X-Fleet-Timestamp": ts, "X-Fleet-Signature": sign(secret, ts, key, body),
         "Idempotency-Key": key, "Content-Type": "application/json"}
    h.update(headers or {})
    return client.post("/webhook", content=body, headers=h)


def test_valid_accepted(env):
    c = TestClient(create_app())
    r = post(c)
    assert r.status_code == 200 and r.json() == {"result": "accepted"}
    ev = c.get("/events").json()
    assert [e["key"] for e in ev] == ["alert-7-opened"] and ev[0]["event"] == "alert.opened"


def test_duplicate(env):
    c = TestClient(create_app())
    post(c)
    r = post(c)
    assert r.status_code == 200 and r.json() == {"result": "duplicate"}
    assert len(c.get("/events").json()) == 1


def test_tampered_body(env):
    c = TestClient(create_app())
    ts = str(int(time.time()))
    r = c.post("/webhook", content=BODY + b" ", headers={
        "X-Fleet-Timestamp": ts, "X-Fleet-Signature": sign(SECRET, ts, "k", BODY),
        "Idempotency-Key": "k"})
    assert r.status_code == 401 and r.json() == {"error": "bad_signature"}


def test_wrong_secret(env):
    r = post(TestClient(create_app()), secret="other")
    assert r.status_code == 401 and r.json() == {"error": "bad_signature"}


def test_stale_timestamp(env):
    r = post(TestClient(create_app()), age=301)
    assert r.status_code == 401 and r.json() == {"error": "stale_timestamp"}


def test_future_timestamp(env):
    r = post(TestClient(create_app()), age=-301)
    assert r.status_code == 401 and r.json() == {"error": "stale_timestamp"}


def test_within_tolerance(env):
    assert post(TestClient(create_app()), age=290).status_code == 200


def test_stale_and_bad_sig_reports_bad_signature(env):
    r = post(TestClient(create_app()), secret="other", age=1000)
    assert r.json() == {"error": "bad_signature"}


@pytest.mark.parametrize("drop", ["X-Fleet-Timestamp", "X-Fleet-Signature", "Idempotency-Key"])
def test_missing_headers(env, drop):
    c = TestClient(create_app())
    ts = str(int(time.time()))
    h = {"X-Fleet-Timestamp": ts, "X-Fleet-Signature": sign(SECRET, ts, "k", BODY),
         "Idempotency-Key": "k"}
    del h[drop]
    assert c.post("/webhook", content=BODY, headers=h).status_code == 400


def test_malformed_headers(env):
    c = TestClient(create_app())
    r = c.post("/webhook", content=BODY, headers={
        "X-Fleet-Timestamp": "abc", "X-Fleet-Signature": "nope", "Idempotency-Key": "k"})
    assert r.status_code == 400


def test_dedupe_survives_restart(env):
    post(TestClient(create_app()))
    r = post(TestClient(create_app()))
    assert r.json() == {"result": "duplicate"}


def test_healthz(env):
    assert TestClient(create_app()).get("/healthz").status_code == 200


def test_secret_required(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "r.db"))
    for val in (None, ""):
        if val is None:
            monkeypatch.delenv("WEBHOOK_SECRET", raising=False)
        else:
            monkeypatch.setenv("WEBHOOK_SECRET", val)
        with pytest.raises(RuntimeError):
            create_app()


def test_replayed_signature_cannot_claim_another_key(env):
    c = TestClient(create_app())
    ts = str(int(time.time()))
    h = {"X-Fleet-Timestamp": ts, "X-Fleet-Signature": sign(SECRET, ts, "alert-7-opened", BODY),
         "Idempotency-Key": "alert-7-opened"}
    assert c.post("/webhook", content=BODY, headers=h).json() == {"result": "accepted"}
    replay = {**h, "Idempotency-Key": "alert-8-opened"}
    r = c.post("/webhook", content=BODY, headers=replay)
    assert r.status_code == 401 and r.json() == {"error": "bad_signature"}
