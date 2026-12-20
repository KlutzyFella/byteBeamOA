import hmac
import json
import time

from dispatcher.core import sign
from dispatcher.worker import Dispatcher


def drain(d: Dispatcher, max_steps: int = 50) -> None:
    for _ in range(max_steps):
        if not d.step():
            return
    raise AssertionError("dispatcher never drained")


def row(db, key):
    return db.execute("SELECT attempts, delivered_at, last_error "
                      "FROM outbox WHERE event_key = %s", (key,)).fetchone()


def test_retries_5xx_then_delivers_with_same_key_and_valid_signature(
        db, receiver, make_config, add_event):
    add_event("alert-7-opened")
    receiver.script = [503, 503, 200]
    d = Dispatcher(make_config())
    drain(d)
    attempts, delivered_at, last_error = row(db, "alert-7-opened")
    assert (attempts, last_error) == (3, None)
    assert delivered_at is not None
    assert receiver.keys() == ["alert-7-opened"] * 3
    for r in receiver.requests:
        ts = r["headers"]["X-Fleet-Timestamp"]
        assert abs(time.time() - int(ts)) < 5
        assert hmac.compare_digest(r["headers"]["X-Fleet-Signature"],
                                   sign("test-secret", ts, r["headers"]["Idempotency-Key"], r["body"]))
        assert r["headers"]["Content-Type"] == "application/json"
    body = receiver.requests[0]["body"]
    assert json.loads(body) == {"event": "alert.opened", "alert": {"alert_id": 1}}
    assert body == json.dumps(json.loads(body), separators=(",", ":")).encode()  # compact


def test_connection_error_is_retried(db, make_config, add_event):
    add_event("alert-1-opened")
    cfg = make_config()
    d = Dispatcher(type(cfg)(**{**cfg.__dict__, "webhook_url": "http://127.0.0.1:1/x"}))
    assert d.step()
    attempts, delivered_at, last_error = row(db, "alert-1-opened")
    assert (attempts, delivered_at) == (1, None)
    assert "ConnectError" in last_error


def test_events_go_out_in_id_order_even_when_first_retries(db, receiver, make_config, add_event):
    add_event("alert-1-opened")
    add_event("alert-1-closed", "alert.closed")
    add_event("alert-2-opened")
    receiver.script = [500, 500, 200]
    drain(Dispatcher(make_config()))
    assert receiver.keys() == ["alert-1-opened"] * 3 + ["alert-1-closed", "alert-2-opened"]


def test_permanent_4xx_dead_letters_and_next_row_still_goes(db, receiver, make_config, add_event):
    add_event("alert-1-opened")
    add_event("alert-2-opened")
    receiver.script = [401, 200]
    drain(Dispatcher(make_config()))
    attempts, delivered_at, last_error = row(db, "alert-1-opened")
    assert delivered_at is None and attempts == 1
    assert last_error.startswith("permanent 401")
    assert db.execute("SELECT next_attempt_at = 'infinity' FROM outbox WHERE event_key = %s",
                      ("alert-1-opened",)).fetchone()[0]
    assert row(db, "alert-2-opened")[1] is not None
    assert receiver.keys() == ["alert-1-opened", "alert-2-opened"]


def test_fresh_instance_resumes_undelivered_rows(db, receiver, make_config, add_event):
    add_event("alert-1-opened")
    add_event("alert-2-opened")
    receiver.script = [200, 500]
    first = Dispatcher(make_config())
    first.step()  # row 1 delivered, then row 2 fails once
    first.step()
    first.close()
    assert row(db, "alert-1-opened")[1] is not None
    assert row(db, "alert-2-opened")[1] is None
    receiver.script = [200]
    drain(Dispatcher(make_config()))
    assert row(db, "alert-2-opened")[1] is not None
    assert row(db, "alert-2-opened")[0] == 2
    assert receiver.keys() == ["alert-1-opened", "alert-2-opened", "alert-2-opened"]
