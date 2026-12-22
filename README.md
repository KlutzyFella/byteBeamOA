# Fleet telemetry: live state and overheat alerts (option B1)

An ingest and query service for an electric-bus fleet. Each bus sends one JSON reading per second over HTTP. The service stores every reading once, keeps each bus's latest state, opens and closes battery overheat alerts, and reports which buses have gone silent.

## Run it

```bash
docker compose up --build
```

The command starts five services:

- `db`, PostgreSQL 16, with the schema from [db/schema.sql](db/schema.sql).
- `api`, the FastAPI service on <http://localhost:8000>.
- `simulator`, 20 buses that each send one reading per second and produce every edge case in the brief.
- `dispatcher`, which sends alert events as signed webhooks. See [Alert webhook](#alert-webhook-optional-extension).
- `receiver`, a stand-in for the customer's system on <http://localhost:9000>, which verifies and stores those webhooks.

Then query it:

```bash
curl -s localhost:8000/devices
curl -s 'localhost:8000/devices/bus-003/telemetry?from=2026-12-20T09:00:00Z&to=2026-12-20T10:00:00Z'
curl -s 'localhost:8000/alerts?status=open'
curl -s localhost:8000/stats
```

bus-017 stops sending 60 seconds after start. `GET /devices` shows it as `offline` 5 minutes after its last reading.

Data persists in the `pgdata` volume across restarts. The simulator starts each bus's `seq` at the current Unix time in milliseconds, so a second `docker compose up` continues from where the first one stopped. To start from an empty database, run `docker compose down -v`.

## Verify it

```bash
scripts/verify.sh
```

The script starts the stack under its own Compose project with short timeouts: bus-017 goes silent after 20 s and counts as offline after 30 s. After 75 s, [scripts/check.py](scripts/check.py) checks every case in the brief through the public API and exits non-zero on any failure.

### Unit and integration tests

Each service has its own tests: 119 in total. The API and dispatcher tests run against a real Postgres, the compose `db` service on host port 55432. Both truncate tables before each test, so run them against a database you can wipe.

Install the dependencies of all four services into one Python 3.12 virtualenv, from the repository root:

```bash
pip install -r api/requirements.txt -r simulator/requirements.txt -r receiver/requirements-dev.txt -r dispatcher/requirements-dev.txt
```

Start Postgres, then run each suite from its own folder:

```bash
docker compose up -d --wait db
(cd api && DATABASE_URL=postgresql://fleet:fleet@localhost:55432/fleet pytest)
(cd simulator && pytest)
(cd receiver && pytest)
(cd dispatcher && pytest)
```

| Suite | Tests | Covers |
|---|---|---|
| `api` | 73 | The alert state machine, clock and input rules, and every case in the brief over HTTP against Postgres |
| `simulator` | 11 | Each scenario's messages and `seq` rules |
| `receiver` | 16 | Signature, timestamp and replay checks, and dedupe across a restart |
| `dispatcher` | 19 | Signing, backoff, retry, in-order delivery, dead-lettering, and resume after a restart, against Postgres |

The dispatcher tests use `TEST_DATABASE_URL` when it is set.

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

The volume is small. 20 buses at 1 Hz is 1.7 million rows a day, about 330 MB with indexes. 200 buses is 17 million rows, about 3.3 GB. Plain PostgreSQL handles both on one node.

I did not pick TimescaleDB, because a hypertable requires every unique index to include the time column. That rules out dedupe on `(device_id, seq)` alone. A time-series database such as InfluxDB lacks transactions across the reading and the alert. Redis would hold the latest state well, but it would be a second store to keep consistent.

## How each case is handled

| Case | What happens |
|---|---|
| The same message arrives twice | The insert hits the primary key `(device_id, seq)` and does nothing. The API answers `{"result":"duplicate"}`. The only change is `last_seen`, because a retransmit still proves the bus is alive. |
| A message arrives out of order | The message is stored. The latest state changes only when the reading's `event_ts` is newer than the one shown. The alert rule ignores a reading whose `seq` is below the last one it processed. |
| The device clock is wrong | See [Wrong device clocks](#wrong-device-clocks). |
| Malformed JSON, or `battery` is missing | The API answers `400` with a reason (`malformed_json`, `missing_battery`, `invalid_field`, or `too_large`). `invalid_field` also covers values the database cannot hold: a `temp_c` outside -100 to 200 °C, a `seq` above the `bigint` range, and a `ts` too far out for a UTC timestamp, such as year 9999 at UTC-5. It writes the raw body, truncated to 4 KiB, to the `rejects` table and counts it in `/stats`. One bad message never stops the service. |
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

The streak counts readings in arrival order and skips any reading whose `seq` is at or below the last one counted. A late reading is stored but never counted. If readings are reordered within the three-reading window, the rule can open an alert that the true order would not open, or close one late. Both errors keep the alert open longer, which is the safer side for a battery.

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
- The webhook secret has a demo default in `docker-compose.yml`. There is no secret rotation. A dead-lettered event has no replay command. It is replayed by setting `next_attempt_at = now()`.
- If the host clock steps, the order of `ts` can disagree with the order of `seq`. I saw this on WSL2: seq 5 carried a `ts` 1.5 s earlier than seq 4. The alert rule follows `seq`, so it still opened and closed correctly. The latest state follows `ts`, so it lagged by a few readings until a newer `ts` arrived.

### What breaks at 200 buses

200 readings a second is fine for one API process and one PostgreSQL node. The first thing to hurt is history. A reading costs 189 bytes with its indexes: 101 bytes of table and 88 bytes of index, measured by inserting 1 million rows. 17 million rows a day makes `telemetry` grow by about 3.3 GB a day, or 1.2 TB a year. Range queries stay fast because of the `(device_id, event_ts)` index, but backups and vacuum slow down. The fix is monthly or daily partitions on `event_ts`, with old partitions dropped or moved to cold storage.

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

### What I would improve with more time

- **Load-test at 200 buses.** The 200-bus estimate above comes from the measured row size, not from a throughput run. I would run the simulator with `NUM_BUSES=200`, then check ingest latency, the connection pool, and Postgres commit time.
- **Retry server errors in the simulator.** It retries only when the API is unreachable. A `500` drops that reading. A real device should retry any 5xx with the same `seq`, which the primary key makes safe.
- **Notify when a bus goes offline.** Offline status is computed when someone asks, so nothing fires at the moment a bus goes silent. A periodic job could write `bus.offline` events to the same outbox.
- **Stop one failing webhook from holding up the rest.** The dispatcher sends events in one global order. Ordering per bus would keep `opened` before `closed` without one failing event blocking every other bus, and it would allow more than one dispatcher, using `SELECT ... FOR UPDATE SKIP LOCKED`.
- **Add cursor pagination and durable counters.** History would page on `(event_ts, seq)`. `/stats` would be computed from the tables instead of process memory.

## Alert webhook (optional extension)

When an alert opens or closes, the ingest transaction also writes a row to the `outbox` table. That row commits with the alert change or not at all, so an alert never exists without its event. An event is never sent for an alert that was rolled back. The pattern is called a transactional outbox.

[dispatcher/](dispatcher/) reads `outbox` in `id` order and sends each event as `POST /webhook` to [receiver/](receiver/):

| Header | Value |
|---|---|
| `X-Fleet-Timestamp` | Unix seconds at send time. Each retry is signed again with a new timestamp. |
| `X-Fleet-Signature` | `sha256=` and the hex HMAC-SHA256 of `"<timestamp>.<idempotency key>." + body`, keyed with `WEBHOOK_SECRET` |
| `Idempotency-Key` | The event key, for example `alert-7-opened`. It is the same on every retry. |

The signature covers the idempotency key. Otherwise an attacker could replay a captured request with a later event's key, and the receiver would drop the real event as a duplicate.

The dispatcher works through the outbox with these rules:

- A 2xx response marks the event delivered.
- A connection error, a timeout, a 5xx, a 408, or a 429 is retried with exponential backoff and jitter. The delay is `min(1 s × 2^n, 30 s) × U(0.5, 1)`. The dispatcher retries the same event until it succeeds, so the customer always receives events in order. An `alert.opened` event never arrives after its `alert.closed`.
- Any other 4xx is permanent. The event is dead-lettered: `next_attempt_at` becomes `infinity`, `last_error` keeps the response, and the dispatcher moves on.
- Attempts and errors are stored in `outbox`, so a restarted dispatcher resumes at the oldest undelivered event. Delivery is at-least-once. A crash after the POST and before the database update sends the event again, and the receiver drops it by `Idempotency-Key`.

The receiver checks each request in this order:

1. It rejects missing headers with `400`.
2. It compares the signature in constant time and rejects a mismatch with `401 bad_signature`.
3. It rejects a timestamp more than 300 s from its own clock with `401 stale_timestamp`. The signature is checked first, so a forged request cannot learn the tolerance window from the error.
4. It stores the `Idempotency-Key` in SQLite with a primary key. A repeated key returns `200 {"result":"duplicate"}`, so the sender stops retrying.

### The receiver outage

```bash
scripts/receiver-outage.sh
```

The script starts the stack and lets alerts flow for 30 s. It then stops `receiver` for 2 minutes while bus-003 and bus-005 keep opening and closing alerts. After it restarts `receiver`, it waits 45 s and compares `outbox` with what the receiver stored. A run on this machine gave:

```
before outage: outbox=5 delivered=5 receiver=5
stopping receiver for 120s
during outage: pending=17 max_attempts=7
retry alert-4-opened attempt=3 in 2.5s: ConnectError
retry alert-4-opened attempt=4 in 8.0s: ConnectError
retry alert-4-opened attempt=5 in 12.1s: ConnectError
retry alert-4-opened attempt=6 in 25.9s: ConnectError
retry alert-4-opened attempt=7 in 28.4s: ConnectError
restarting receiver, draining for 45s
outbox events:          27
still pending:          0
dead-lettered:          0
receiver unique events: 27
duplicates dropped:     0
events retried:         1
PASS  every event delivered once after a 120s receiver outage
```

17 events queued during the outage. Only the oldest, `alert-4-opened`, was retried, because the dispatcher sends in order and the other 16 waited behind it. Each of them went through on its first attempt once the receiver was back. The gap between attempts is longer than the backoff delay, because a connection to a stopped container takes a few seconds to fail. No event was sent twice in this run, so the receiver dropped none. [receiver/tests](receiver/tests/) covers the duplicate path, and so does a restart of the receiver on the same SQLite file.

`WEBHOOK_SECRET` defaults to `local-demo-secret` so that `docker compose up` works with no setup. Set it in the environment or in `.env` for anything beyond a demo.

## Repository layout

```
docker-compose.yml   all services
db/schema.sql        tables and indexes
api/                 FastAPI service and its tests
simulator/           20-bus simulator and its tests
dispatcher/          outbox dispatcher: signs, retries, and sends alert events
receiver/            webhook receiver: verifies signatures, drops duplicates
scripts/verify.sh    end-to-end check of every case
scripts/receiver-outage.sh   2-minute receiver outage demo
docs/PLAN.md         the design written before the code
```
