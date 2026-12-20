import json
import random
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scenarios import SCENARIOS, make_bus  # noqa: E402

T0 = datetime(2026, 12, 18, 10, 0, 0, tzinfo=timezone.utc)


def run(device_id, ticks, seed=1):
    bus = make_bus(device_id, random.Random(seed))
    out = []
    for k in range(ticks):
        out.extend((k, s) for s in bus.tick(k, T0 + timedelta(seconds=k)))
    return bus, out


def msgs(out):
    """Valid messages with a battery, in send order."""
    res = []
    for _, s in out:
        try:
            m = json.loads(s.body)
        except ValueError:
            continue
        if "battery" in m:
            res.append(m)
    return res


def temps(out):
    return [m["battery"]["temp_c"] for m in msgs(out)]


def test_message_matches_contract():
    _, out = run("bus-001", 3)
    m = json.loads(out[0][1].body)
    assert set(m) == {"device_id", "seq", "ts", "battery", "gps"}
    assert m["device_id"] == "bus-001" and m["seq"] == 1
    assert m["ts"] == "2026-12-18T10:00:00.000Z"
    assert set(m["battery"]) == {"soc", "temp_c"} and set(m["gps"]) == {"lat", "lon"}
    assert [json.loads(s.body)["seq"] for _, s in out] == [1, 2, 3]
    assert ", " not in out[0][1].body and ": " not in out[0][1].body


def test_normal_bus_temp_stays_in_range():
    _, out = run("bus-001", 500)
    assert all(30 <= t <= 45 for t in temps(out))


def test_overheat_matches_brief_and_repeats():
    _, out = run("bus-003", 36)
    t = temps(out)
    assert t[:8] == [54, 56, 57, 58, 56, 52, 53, 49]
    assert all(38 <= x <= 42 for x in t[8:18])
    assert t[18:26] == [54, 56, 57, 58, 56, 52, 53, 49]


def test_glitch_never_three_hot_in_a_row():
    _, out = run("bus-004", 400)
    t = temps(out)
    assert t.count(60.0) == 20
    run_len = 0
    for x in t:
        run_len = run_len + 1 if x > 55 else 0
        assert run_len < 3


def test_hysteresis_cycle_never_dips_below_50_while_open():
    _, out = run("bus-005", 3 + 60 + 1 + 20 + 3 + 5)
    t = temps(out)
    assert t[:3] == [57, 57, 57]
    assert all(51 <= x <= 57 for x in t[3:63])
    assert t[63] == 45
    assert all(x > 30 for x in t[64:84])
    assert t[84:87] == [57, 57, 57]


def test_duplicate_resends_identical_bytes_without_new_seq():
    bus, out = run("bus-002", 31)
    resends = [(k, s) for k, s in out if s.label]
    assert [k for k, _ in resends] == [10, 20, 30]
    for k, s in resends:
        prev = [x for kk, x in out if kk == k - 1 and not x.label][0]
        assert s.body == prev.body
    assert bus.seq == 31
    assert [m["seq"] for m in msgs(out)][:3] == [1, 2, 3]


def test_malformed_extras_do_not_advance_seq_and_alternate():
    bus, out = run("bus-010", 41)
    extras = [s for _, s in out if s.label]
    assert len(extras) == 4
    with_battery_seq = [m["seq"] for m in msgs(out)]
    assert bus.seq == 41
    assert with_battery_seq == list(range(1, 42))
    for s in (extras[0], extras[2]):
        try:
            json.loads(s.body)
            raise AssertionError("expected invalid json")
        except ValueError:
            pass
    for s in (extras[1], extras[3]):
        assert "battery" not in json.loads(s.body)


def test_out_of_order_sends_next_before_held():
    bus, out = run("bus-006", 25)
    seqs = [json.loads(s.body)["seq"] for _, s in out]
    i = seqs.index(11)  # tick 10 holds seq 11
    assert seqs[i - 1 : i + 1] == [12, 11]
    assert sorted(seqs) == list(range(1, bus.seq + 1))
    assert len(set(seqs)) == len(seqs)


def test_clock_past_and_future_use_real_next_seq():
    for dev, check in (
        ("bus-008", lambda ts: ts.startswith("1970-")),
        ("bus-009", lambda ts: ts.startswith("2026-12-19")),
    ):
        bus, out = run(dev, 31)
        bad = [json.loads(s.body) for _, s in out if s.label]
        assert len(bad) == 2 and all(check(m["ts"]) for m in bad)
        assert [json.loads(s.body)["seq"] for _, s in out] == list(range(1, 32))


def test_registry_covers_scenario_buses():
    assert set(SCENARIOS) == {f"bus-00{i}" for i in (2, 3, 4, 5, 6, 8, 9)} | {"bus-010"}


def test_seq_starts_at_first_seq_and_1970_bus_stays_in_1970():
    bus = make_bus("bus-008", random.Random(1), first_seq=1_800_000_000)
    now = datetime(2026, 12, 20, tzinfo=timezone.utc)
    msgs = [json.loads(s.body) for k in range(16) for s in bus.tick(k, now)]
    assert msgs[0]["seq"] == 1_800_000_000
    assert msgs[-1]["ts"].startswith("1970-01-0")
