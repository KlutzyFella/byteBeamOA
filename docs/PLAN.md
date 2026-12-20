# Plan: ByteBeam option B1, live fleet state and overheat alerts

## Goal

An electric-bus operator wants to see every bus's latest state, read one bus's history, get an alert when a battery overheats, and know when a bus stops sending data. The deliverable is a repo where `docker compose up` starts a Postgres database, an ingest and query API, and a simulator of 20 buses. The simulator produces every edge case in the brief. The README answers the customer questions, the triage question and the known limits.

The smallest change that meets this is one API service with four endpoints (`POST /ingest`, `GET /devices`, `GET /devices/{id}/telemetry`, `GET /alerts`), one Postgres database, one simulator script and the README. The optional signed webhook is phase 2. Phase 1 leaves room for it with an outbox table, so phase 2 adds a worker and does not rework the ingest path.

## Decisions

| Decision | Pick | Alternative | Why |
|---|---|---|---|
| Transport | HTTP `POST /ingest` | MQTT through Mosquitto | The brief recommends HTTP and MQTT earns no marks. HTTP status codes report rejects to the device directly. |
| Language | Python 3.12, FastAPI, psycopg 3 | Go, net/http, pgx | Pydantic parses the message at the boundary in about 20 lines. Reviewers read Python quickly. At 20 msg/s the language is not the bottleneck. At 20,000 msg/s the per-message transaction is the bottleneck in either language (see Known limits). |
| Database | PostgreSQL 16 | TimescaleDB, InfluxDB, Redis plus a TSDB | The alert rule is a per-bus state machine that must change atomically with the insert. Postgres gives transactions, row locks, `ON CONFLICT` for dedupe and a partial unique index for "one open alert per bus". A TimescaleDB hypertable requires every unique index to include `ts`, so it cannot enforce dedupe on `(device_id, seq)` alone. Volume is 1.7M rows a day at 20 buses, which plain Postgres handles. |
| Ordering key for the alert streak | `seq` | device `ts`, arrival order | `seq` is immune to wrong device clocks. The dedupe key already assumes `seq` is a per-device counter that never resets, so the alert rule uses the same assumption. |
| Liveness clock | server `received_at` | device `ts` | A bus whose clock says 1970 is still alive. Online or offline is computed at read time as `now() - last_seen < 5 min`, so no background job is needed. |

## Data shape

```sql
-- every accepted reading, stored once
telemetry(
  device_id   text        not null,
  seq         bigint      not null,
  ts          timestamptz not null,  -- what the device sent
  event_ts    timestamptz not null,  -- ts if plausible, else received_at
  received_at timestamptz not null,  -- server clock
  clock_ok    boolean     not null,
  soc         real        not null,
  temp_c      real        not null,
  lat         double precision,      -- gps is optional; battery is required
  lon         double precision,
  primary key (device_id, seq)
);
create index on telemetry (device_id, event_ts);

-- one row per bus; the row lock serializes ingest per bus
devices(
  device_id      text primary key,
  last_seen      timestamptz not null, -- max received_at
  latest_event_ts timestamptz not null,
  soc real, temp_c real, lat double precision, lon double precision,
  hot_streak     int    not null default 0, -- alert state machine
  last_alert_seq bigint not null default -1
);

alerts(
  alert_id   bigserial primary key,
  device_id  text not null,
  status     text not null check (status in ('open','closed')),
  opened_at  timestamptz not null,  -- event_ts of the third hot reading
  closed_at  timestamptz,
  max_temp_c real not null
);
create unique index one_open_alert on alerts (device_id) where status = 'open';

-- every rejected message, kept for triage
rejects(id bigserial, received_at timestamptz, reason text, device_id text null, body text);

-- phase 2: alert events written in the same transaction as the alert change
outbox(id bigserial, event_key text unique, payload jsonb, attempts int, next_attempt_at timestamptz, delivered_at timestamptz);
```

## Alert state machine

`app/alerts.py` holds a pure function with no database access:

```python
@dataclass(frozen=True)
class Normal:   streak: int          # consecutive readings above 55
@dataclass(frozen=True)
class Alerting: alert_id: int; max_temp_c: float
AlertState = Normal | Alerting

Effect = None | OpenAlert(temp) | RaiseMax(alert_id, temp) | CloseAlert(alert_id)

def step(state: AlertState, temp_c: float) -> tuple[AlertState, Effect]
```

| State | Reading | Next state | Effect |
|---|---|---|---|
| `Normal(n)` | > 55 and n + 1 = 3 | `Alerting` | `OpenAlert` |
| `Normal(n)` | > 55 and n + 1 < 3 | `Normal(n+1)` | none |
| `Normal(n)` | <= 55 | `Normal(0)` | none |
| `Alerting` | < 50 | `Normal(0)` | `CloseAlert` |
| `Alerting` | >= 50, above the max | `Alerting` | `RaiseMax` |
| `Alerting` | >= 50, not above the max | `Alerting` | none |

The brief's example is the first unit test: readings 54, 56, 57, 58 open the alert at 58. Readings 56, 52, 53 keep it open, and 49 closes it. In the database the state is `devices.hot_streak` plus the existence of an open alert row. The shell loads the state, calls `step`, and writes the effect.

## Ingest path

`POST /ingest` runs one transaction:

1. Parse the body with pydantic. Bad JSON, a missing `battery` or a wrong type returns 400, writes a `rejects` row and increments a counter. The process keeps running.
2. Classify the clock (pure function in `app/clock.py`). `ts` is plausible if it is no more than 5 minutes ahead of `received_at` and no more than 7 days behind it. Otherwise `clock_ok = false` and `event_ts = received_at`. The original `ts` is kept.
3. `INSERT ... ON CONFLICT (device_id, seq) DO NOTHING RETURNING`. No row returned means a duplicate. The handler returns 200 `{"result":"duplicate"}` and changes nothing else.
4. Upsert the `devices` row and `SELECT ... FOR UPDATE`. Set `last_seen = greatest(last_seen, received_at)`. Replace the latest battery and GPS only if `event_ts > latest_event_ts`. A late out-of-order message is stored but does not overwrite newer state.
5. If `seq > last_alert_seq`, run `step` and apply its effect. A late reading does not count toward the streak, because the streak is already past it.
6. Commit.

Counters for accepted, duplicate, clock-corrected and rejected-by-reason messages are exposed at `GET /stats`.

## Scenario coverage

The simulator gives each scenario to a fixed bus, so the demo gives the same results on every run.

| Case in the brief | Simulator | System |
|---|---|---|
| Duplicate `device_id` + `seq` | bus-002 resends its previous message every 10 s | `ON CONFLICT DO NOTHING`, counted as duplicate |
| Out of order | bus-006 holds one message and sends it after the next one | stored; latest state keeps the newer `event_ts` |
| Wrong clock | bus-008 sends `ts` in 1970 every 15 s, bus-009 sends `ts` one day ahead | stored with `clock_ok=false`, `event_ts=received_at`, counted |
| Malformed JSON or no battery | bus-010 sends broken JSON and a message with no `battery` on a cycle | 400, `rejects` row, counter |
| Goes silent | bus-017 stops after `SILENT_AFTER_S` (default 60 s) | shows `offline` 5 minutes after its last message |
| Overheat | bus-003 loops the brief's example, 54 56 57 58 56 52 53 49 | one alert opens and closes per loop |
| Single hot glitch | bus-004 sends one 60 reading among normal readings | no alert |
| Hovering near 55 | bus-005 moves between 51 and 57 after an alert opens | one alert stays open, no flapping |

The other buses send normal readings with a small random walk.

## Layout

```
docker-compose.yml        postgres, api, simulator (phase 2 adds dispatcher, receiver)
db/schema.sql             mounted into postgres initdb
api/                      Dockerfile, pyproject.toml
  app/main.py             FastAPI routes, kept thin
  app/models.py           pydantic message model, the boundary
  app/clock.py            pure clock classification
  app/alerts.py           pure state machine
  app/ingest.py           the transaction
  app/queries.py          read endpoints
  tests/                  unit tests for alerts and clock, integration tests for ingest
simulator/sim.py          asyncio, 20 buses, scenario per bus
scripts/verify.sh         brings the stack up and checks every case through the API
README.md
```

## Phases

Each phase ends in a check that runs before the next phase starts.

1. Skeleton. Compose file, schema and an empty FastAPI app. Check: `docker compose up` and `GET /healthz` returns 200.
2. Pure core. `alerts.step`, `clock.classify` and the pydantic model, with unit tests that include the brief's example. Check: `pytest` passes.
3. Ingest and reads. The transaction and the three GET endpoints. Integration tests run against the real Postgres for dedupe, out-of-order, clock and reject handling. Check: `pytest` passes against the compose database.
4. Simulator. Check: `scripts/verify.sh` runs for about 90 s and asserts every row of the scenario table through the public API. The offline check uses a test-only `OFFLINE_AFTER_S` override, so it does not wait 5 minutes.
5. README. The database choice, how to run, how wrong clocks are handled, 5 to 10 customer questions with assumptions, a triage note for bus-017, and known limits at 200 and 20,000 buses.
6. Phase 2, optional. A dispatcher worker drains `outbox`, signs `timestamp.key.body` with HMAC-SHA256, and sends `X-Fleet-Signature`, `X-Fleet-Timestamp` and `Idempotency-Key` headers. It retries with exponential backoff and jitter, and keeps the retry state in the database so it survives restarts. A receiver service verifies the signature, refuses timestamps older than 5 minutes and drops repeated idempotency keys. `scripts/receiver-outage.sh` stops the receiver for 2 minutes, restarts it and shows from the logs that every event arrived once.

## Throughput checkpoint

- **Blocking first steps.** Phases 1 and 2 fix the schema, the message model and the state machine. Everything else depends on them.
- **Independent workstreams.** After phase 2, the API work (`api/`) and the simulator (`simulator/`) touch disjoint files and can run in parallel. The README can be drafted alongside them. Phase 2 of the plan (`dispatcher`, `receiver/`) comes after phase 3.
- **Shared mutable state.** `db/schema.sql` and the message contract. Both are frozen after phase 2. Changing either afterwards goes through me.
- **Smallest safe decomposition.** Two delegates: one owns `api/` and `db/`, and one owns `simulator/`. I own the plan, the review, `verify.sh` and the README. The API is a single owner because ingest, schema and reads share one transaction design.

## Open questions for you

1. Python or Go for the API? I picked Python.
2. Do phase 2, the optional signed webhook? I recommend it, because the outbox design makes it a contained addition.
