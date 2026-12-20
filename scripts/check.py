"""Assert every scenario from the brief through the public API of a running stack.

Usage: python3 scripts/check.py [base_url]
Expects the simulator to have run for at least SILENT_AFTER_S + OFFLINE_AFTER_S seconds.
"""

import json
import sys
import time
import urllib.error
import urllib.request
from collections import Counter
from datetime import datetime, timedelta, timezone

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8000"
failures: list[str] = []


def get(path: str):
    with urllib.request.urlopen(BASE + path, timeout=10) as resp:
        return json.load(resp)


def status_of(path: str) -> int:
    try:
        with urllib.request.urlopen(BASE + path, timeout=10) as resp:
            return resp.status
    except urllib.error.HTTPError as err:
        return err.code


def post(body: bytes) -> tuple[int, dict]:
    req = urllib.request.Request(BASE + "/ingest", data=body, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.load(resp)
    except urllib.error.HTTPError as err:
        return err.code, json.load(err)


def check(name: str, ok: bool, detail: object = "") -> None:
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  ({detail})" if detail != "" else ""))
    if not ok:
        failures.append(name)


def history(device_id: str) -> list[dict]:
    now = datetime.now(timezone.utc)
    frm = (now - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    to = (now + timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return get(f"/devices/{device_id}/telemetry?from={frm}&to={to}")


PROBE = f"probe-{int(time.time())}"
devices = {d["device_id"]: d for d in get("/devices") if not d["device_id"].startswith("probe-")}
alerts = get("/alerts")
stats = get("/stats")
alerts_by_device = Counter(a["device_id"] for a in alerts)

check("GET /devices lists 20 buses", len(devices) == 20, len(devices))
check("silent bus-017 is offline", devices.get("bus-017", {}).get("status") == "offline", devices.get("bus-017"))
online = [d for d, v in devices.items() if v["status"] == "online"]
check("the other 19 buses are online", len(online) == 19, len(online))

check("bus-002 duplicates counted by the API", stats["duplicate"] > 0, stats["duplicate"])

seqs = sorted(r["seq"] for r in history("bus-006"))
check("bus-006 out-of-order messages all stored", seqs == list(range(seqs[0], seqs[-1] + 1)), f"{len(seqs)} rows")
late_ts = (datetime.now(timezone.utc) - timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
newer = json.dumps({"device_id": PROBE, "seq": 2, "ts": datetime.now(timezone.utc).isoformat(),
                    "battery": {"soc": 50.0, "temp_c": 30.0}}).encode()
late = json.dumps({"device_id": PROBE, "seq": 1, "ts": late_ts, "battery": {"soc": 99.0, "temp_c": 31.0}}).encode()
results = [post(newer)[1].get("result"), post(late)[1].get("result"), post(newer)[1].get("result")]
probe = next(d for d in get("/devices") if d["device_id"] == PROBE)
check("probe: late message stored, latest keeps newest ts", results[:2] == ["stored", "stored"]
      and probe["battery"]["soc"] == 50.0, (results, probe["battery"]))
check("probe: same device_id and seq again is a duplicate", results[2] == "duplicate", results)

for bus in ("bus-008", "bus-009"):
    bad = [r for r in history(bus) if not r["clock_ok"]]
    check(f"{bus} wrong-clock readings kept and flagged", len(bad) > 0, f"{len(bad)} flagged, e.g. ts={bad[0]['ts'] if bad else None}")
check("clock corrections counted", stats["clock_corrected"] > 0, stats["clock_corrected"])

rejected = stats["rejected"]
check("malformed JSON rejected and counted", rejected.get("malformed_json", 0) > 0, rejected)
check("missing battery rejected and counted", rejected.get("missing_battery", 0) > 0, rejected)
code, body = post(b'{"device_id":"bus-010","seq":')
check("malformed JSON returns 400", code == 400, body)
check("service still healthy after rejects", status_of("/healthz") == 200)

bus3 = [a for a in alerts if a["device_id"] == "bus-003"]
bus3_history = history("bus-003")
seconds_of = lambda temp: {r["event_ts"][:19] for r in bus3_history if r["battery"]["temp_c"] == temp}
check("bus-003 brief sequence opened and closed alerts", any(a["status"] == "closed" for a in bus3), bus3[:2])
check("bus-003 alerts peak at 58", bus3 and all(a["max_temp_c"] == 58 for a in bus3), {a["max_temp_c"] for a in bus3})
check("bus-003 opens at the 58, the third reading above 55", all(a["opened_at"][:19] in seconds_of(58) for a in bus3),
      [a["opened_at"] for a in bus3])
check("bus-003 closes at the 49, not at 52 or 53", all(a["closed_at"][:19] in seconds_of(49) for a in bus3 if a["closed_at"]),
      [a["closed_at"] for a in bus3])
check("bus-004 single hot glitch never alerts", alerts_by_device["bus-004"] == 0, alerts_by_device["bus-004"])
check("bus-005 hovering 51..57 is exactly one alert", alerts_by_device["bus-005"] == 1,
      [a for a in alerts if a["device_id"] == "bus-005"])
check("?status=open returns only open", all(a["status"] == "open" for a in get("/alerts?status=open")))
check("?status=closed returns only closed", all(a["status"] == "closed" for a in get("/alerts?status=closed")))
check("?status=bogus is a 400", status_of("/alerts?status=bogus") == 400)
check("unknown bus history is a 404", status_of("/devices/nope/telemetry?from=2026-01-01T00:00:00Z&to=2026-01-02T00:00:00Z") == 404)

print(f"\n{len(failures)} failed" if failures else "\nall checks passed")
sys.exit(1 if failures else 0)
