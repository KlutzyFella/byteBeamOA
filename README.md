# Fleet telemetry: live state and overheat alerts (option B1)

An ingest and query service for an electric-bus fleet. Each bus sends one JSON reading per second over HTTP. The service stores every reading once, keeps each bus's latest state, opens and closes battery overheat alerts, and reports which buses have gone silent.

## Run it

```bash
docker compose up --build
```

The command starts four containers:

- `db`, PostgreSQL 16, with the schema from [db/schema.sql](db/schema.sql).
- `api`, the FastAPI service on <http://localhost:8000>.
- `simulator`, 20 buses that each send one reading per second and produce every edge case in the brief.
- `dispatcher` and `receiver`, the signed alert webhook. See [Alert webhook](#alert-webhook-optional-extension).

Then query it:

```bash
curl -s localhost:8000/devices
curl -s 'localhost:8000/devices/bus-003/telemetry?from=2026-12-20T09:00:00Z&to=2026-12-20T10:00:00Z'
curl -s 'localhost:8000/alerts?status=open'
curl -s localhost:8000/stats
```

bus-017 stops sending 60 seconds after start. `GET /devices` shows it as `offline` 5 minutes after its last reading.

## Verify it

```bash
scripts/verify.sh
```

The script starts the stack under its own Compose project with short timeouts: bus-017 goes silent after 20 s and counts as offline after 30 s. After 75 s, [scripts/check.py](scripts/check.py) checks every case in the brief through the public API and exits non-zero on any failure.

Unit and integration tests for the API run against a real Postgres:

```bash
docker compose up -d db
cd api && pip install -r requirements.txt && DATABASE_URL=postgresql://fleet:fleet@localhost:55432/fleet pytest
```

## API

| Endpoint | Returns |
|---|---|
| `POST /ingest` | `200 {"result":"stored"\|"duplicate","clock_ok":bool}`, or `400 {"error":reason,"detail":...}` |
| `GET /devices` | One entry per bus: `last_seen`, `status` (`online` or `offline`), the latest `battery` and `gps` |
| `GET /devices/{id}/telemetry?from=&to=` | The bus's readings with `from <= event_ts < to`, oldest first. `404` for an unknown bus. |
| `GET /alerts[?status=open\|closed]` | Alerts, newest first |
| `GET /stats` | Counters since process start: accepted, duplicate, clock_corrected, rejected by reason |
| `GET /healthz` | `200` when the database answers |

## Why PostgreSQL

The alert rule is a per-bus state machine. Its state has to change in the same transaction as the insert of the reading that moved it. Otherwise a crash between the two writes loses or doubles an alert. PostgreSQL gives the service four things it needs:

- `PRIMARY KEY (device_id, seq)` with `ON CONFLICT DO NOTHING` stores a duplicate once and tells the service it was a duplicate.
- `SELECT ... FOR UPDATE` on the bus's `devices` row serializes concurrent readings for one bus. Readings for different buses never wait on each other.
- A partial unique index, `alerts (device_id) WHERE status = 'open'`, makes a second open alert for one bus impossible, even if the code has a bug.
- An index on `(device_id, event_ts)` answers the history query with one range scan.

The volume is small. 20 buses at 1 Hz is 1.7 million rows a day, and 200 buses is 17 million. Plain PostgreSQL handles both on one node.

I did not pick TimescaleDB, because a hypertable requires every unique index to include the time column. That rules out dedupe on `(device_id, seq)` alone. A time-series database such as InfluxDB lacks transactions across the reading and the alert. Redis would hold the latest state well, but it would be a second store to keep consistent.

## How each case is handled

| Case | What happens |
|---|---|
| The same message arrives twice | The insert hits the primary key `(device_id, seq)` and does nothing. The API answers `{"result":"duplicate"}` and changes no state. |
| A message arrives out of order | The message is stored. The latest state changes only when the reading's `event_ts` is newer than the one shown. The alert rule ignores a reading whose `seq` is below the last one it processed. |
| The device clock is wrong | See [Wrong device clocks](#wrong-device-clocks). |
| Malformed JSON, or `battery` is missing | The API answers `400` with a reason (`malformed_json`, `missing_battery`, `invalid_field`, or `too_large`). It writes the raw body, truncated to 4 KiB, to the `rejects` table and counts it in `/stats`. One bad message never stops the service. |
| A bus goes silent | `GET /devices` computes `status` at read time. A bus is `offline` when `now() - last_seen` is 5 minutes or more. No background job is needed, so the status is never stale. |

### Wrong device clocks

Every reading has two times. `ts` is what the device sent. `received_at` is the server clock. A reading's `ts` is plausible when it is at most 5 minutes ahead of `received_at` and at most 7 days behind it. The 7-day window lets a bus upload a backlog after a long time out of coverage.

When `ts` is not plausible, the reading is stored anyway, with three changes:

- `clock_ok` is `false`.
- `event_ts` is set to `received_at`, so the reading appears in history at the time it arrived, not in 1970.
- `/stats` counts it under `clock_corrected`.

The original `ts` is kept and returned by the history endpoint. Nothing is lost, the customer can see which buses have bad clocks, and a bus with a clock stuck one day ahead cannot pin its "latest" state for a day.

`last_seen`, and so online or offline, always uses `received_at`. A bus with a broken clock is still alive.

### The alert rule

[api/app/alerts.py](api/app/alerts.py) is a pure function, `step(state, temp_c) -> (state, effect)`, over two states:

| State | Reading | Next state | Effect |
|---|---|---|---|
| `Normal(n)` | above 55, third in a row | `Alerting` | open an alert |
| `Normal(n)` | above 55, fewer than three in a row | `Normal(n+1)` | none |
| `Normal(n)` | 55 or below | `Normal(0)` | none |
| `Alerting` | below 50 | `Normal(0)` | close the alert |
| `Alerting` | 50 or above | `Alerting` | raise `max_temp_c` if higher |

The ingest transaction loads the state from the database, calls `step`, and writes the effect. The readings in the brief's example, 54, 56, 57, 58, 56, 52, 53, 49, open one alert at 58 and close it at 49. A unit test checks that sequence. `opened_at` and `closed_at` are the `event_ts` of the readings that opened and closed the alert.

The streak counts readings in `seq` order, not arrival order. A late reading that arrives after newer ones is stored but does not count, because the streak has already moved past it.

## Simulator scenarios

Each edge case belongs to one bus, so every run gives the same results.

| Bus | Behaviour |
|---|---|
| bus-002 | Resends its previous message every 10 s |
| bus-003 | Loops the brief's example: 54 56 57 58 56 52 53 49 |
| bus-004 | One reading of 60 every 20 s. It never alerts. |
| bus-005 | Opens an alert, then moves between 51 and 57. The alert stays open, with no flapping. |
| bus-006 | Every 10 s, sends seq n+1 before seq n |
| bus-008 | Every 15 s, a reading with `ts` in 1970 |
| bus-009 | Every 15 s, a reading with `ts` one day ahead |
| bus-010 | Every 10 s, an extra message: broken JSON, or a message with no `battery` |
| bus-017 | Stops sending after `SILENT_AFTER_S` (60 s by default) |

The other buses send normal readings.

## Questions for the customer

1. Does `seq` ever reset, for example after a device reboot or a firmware update? *Assumption:* `seq` is a per-device counter that never resets. Both dedupe and the alert streak depend on this. If `seq` does reset, the key becomes `(device_id, boot_id, seq)`.
2. Do devices buffer readings while out of coverage and upload them later? How far back? *Assumption:* yes, up to 7 days. Older timestamps are treated as a wrong clock.
3. Are 55 °C and 50 °C right for every bus and battery model, or do they vary by pack, chemistry, or ambient temperature? *Assumption:* one fixed pair for the whole fleet.
4. Who acts on an alert, and how fast must they hear about it? *Assumption:* an operations team polls `/alerts` or receives the webhook within seconds. Escalation is out of scope.
5. Should a bus that goes offline while an alert is open keep that alert open? *Assumption:* yes. An overheating bus that went silent needs more attention, not less.
6. How long must raw readings be kept, and at what resolution? *Assumption:* full 1 Hz resolution, with no retention limit in this version.
7. Is 5 minutes the right offline threshold for buses parked overnight in a depot with the device asleep? *Assumption:* yes, and a sleeping bus shows as offline.
8. Who may call the API, and does each depot see only its own buses? *Assumption:* one trusted internal client, so no authentication in this version.
9. Is GPS ever missing, for example in a tunnel or a depot? *Assumption:* GPS is optional and the reading is accepted without it. `battery` is required, as the brief says.

## Triage: bus-017 stopped showing data at 10:00

Work from the bus toward the API, and stop at the first layer where data is missing.

1. **Is the API serving stale data?** Run `GET /devices`. If bus-017 shows `last_seen` 10:00 and other buses are current, the API and the database are working. The problem is on bus-017's path.
2. **Did readings arrive but get rejected?** Run `SELECT reason, count(*) FROM rejects WHERE device_id = 'bus-017' AND received_at > '10:00' GROUP BY 1`, and check the `rejected` counters in `GET /stats`. A firmware update that renamed `battery` would show up here as `missing_battery`.
3. **Did readings arrive with a broken clock?** Run `SELECT * FROM telemetry WHERE device_id = 'bus-017' ORDER BY received_at DESC LIMIT 5`. If the rows exist but `clock_ok` is false, the readings arrived with a bad `ts`. They are filed under `received_at`, so check that the history query window covers it.
4. **Did requests reach the API at all?** Search the API logs (`docker compose logs api`) for bus-017 and for 5xx responses or database errors around 10:00. Nothing at all means the requests never reached the API.
5. **Is the network path up?** Check the load balancer or ingress logs for the device's IP, and the SIM's data session with the telematics provider.
6. **Is the device alive?** Ask the depot whether bus-017 was switched off, parked, or in for service at 10:00. Check the telematics device's own status page or logs, if it has them.

## Known limits

### What I skipped

- No authentication or TLS on the API.
- No pagination beyond a `limit` on the history endpoint.
- No retention policy or downsampling. Rows grow without limit.
- `/stats` counters live in process memory. They reset on restart and are per process. The `rejects` table is the durable record.
- No schema migrations tool. `db/schema.sql` runs once on an empty volume.

### What breaks at 200 buses

200 readings a second is fine for one API process and one PostgreSQL node. The first thing to hurt is history: 17 million rows a day makes the `telemetry` table grow by about 1.5 GB a day with indexes. Range queries stay fast because of the `(device_id, event_ts)` index, but backups and vacuum slow down. The fix is monthly or daily partitions on `event_ts`, with old partitions dropped or moved to cold storage.

### What breaks at 20,000 buses

20,000 readings a second breaks the design of one transaction per HTTP request:

- One commit per reading is about 20,000 commits a second. A single PostgreSQL node with synchronous commit cannot keep up.
- One HTTP request per reading costs a TCP and TLS round trip each. Devices should batch, or use MQTT with persistent connections.
- The `devices` row lock per reading is fine for contention, because each bus has its own row. The write rate to `devices` still doubles the write load.

What I would do next:

1. Put a durable log between ingest and storage, such as Kafka, Redpanda, or NATS JetStream, partitioned by `device_id`. Ingest only validates and appends, so it is cheap and stateless.
2. Run the alert state machine as a consumer that keeps each bus's state in memory, because one partition owns each bus. Write alert transitions to PostgreSQL. The pure `step` function moves unchanged.
3. Write readings to a columnar or time-series store in batches, such as ClickHouse or TimescaleDB with dedupe on a ReplacingMergeTree or upsert key.
4. Keep the latest state in Redis or in a small PostgreSQL table that the consumer updates in batches.
5. Add per-device rate limits and authentication with device certificates.

## Alert webhook (optional extension)

_To be filled in when phase 2 lands._

## Repository layout

```
docker-compose.yml   all services
db/schema.sql        tables and indexes
api/                 FastAPI service and its tests
simulator/           20-bus simulator and its tests
scripts/verify.sh    end-to-end check of every case
docs/PLAN.md         the design written before the code
```
