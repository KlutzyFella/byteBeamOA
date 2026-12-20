-- Applied once by the postgres image on first start (docker-entrypoint-initdb.d).

-- Every accepted reading, stored once per (device_id, seq).
CREATE TABLE telemetry (
    device_id   text             NOT NULL,
    seq         bigint           NOT NULL,
    ts          timestamptz      NOT NULL, -- as sent by the device
    event_ts    timestamptz      NOT NULL, -- ts if plausible, else received_at
    received_at timestamptz      NOT NULL, -- server clock
    clock_ok    boolean          NOT NULL,
    soc         real             NOT NULL,
    temp_c      real             NOT NULL,
    lat         double precision,
    lon         double precision,
    PRIMARY KEY (device_id, seq)
);
CREATE INDEX telemetry_device_event_ts ON telemetry (device_id, event_ts);

-- One row per bus. Ingest locks this row, which serializes all writes for one bus.
CREATE TABLE devices (
    device_id       text PRIMARY KEY,
    last_seen       timestamptz      NOT NULL, -- max received_at, drives online/offline
    latest_event_ts timestamptz      NOT NULL, -- event_ts of the reading shown as latest
    soc             real             NOT NULL,
    temp_c          real             NOT NULL,
    lat             double precision,
    lon             double precision,
    hot_streak      int              NOT NULL DEFAULT 0,  -- consecutive readings above 55
    last_alert_seq  bigint           NOT NULL DEFAULT -1  -- highest seq fed to the alert rule
);

CREATE TABLE alerts (
    alert_id   bigserial PRIMARY KEY,
    device_id  text        NOT NULL,
    status     text        NOT NULL CHECK (status IN ('open', 'closed')),
    opened_at  timestamptz NOT NULL,
    closed_at  timestamptz,
    max_temp_c real        NOT NULL,
    CHECK ((status = 'open') = (closed_at IS NULL))
);
-- A bus has at most one open alert.
CREATE UNIQUE INDEX alerts_one_open_per_device ON alerts (device_id) WHERE status = 'open';
CREATE INDEX alerts_status_opened ON alerts (status, opened_at);

-- Every rejected message, kept for triage.
CREATE TABLE rejects (
    id          bigserial PRIMARY KEY,
    received_at timestamptz NOT NULL,
    reason      text        NOT NULL,
    device_id   text,       -- when it could be read from the body
    body        text        NOT NULL -- truncated to 4 KiB
);
CREATE INDEX rejects_device_received ON rejects (device_id, received_at);

-- Alert events for the customer webhook, written in the same transaction as the alert change.
CREATE TABLE outbox (
    id              bigserial PRIMARY KEY,
    event_key       text        NOT NULL UNIQUE, -- idempotency key, e.g. "alert-7-opened"
    payload         jsonb       NOT NULL,
    created_at      timestamptz NOT NULL DEFAULT now(),
    attempts        int         NOT NULL DEFAULT 0,
    next_attempt_at timestamptz NOT NULL DEFAULT now(),
    last_error      text,
    delivered_at    timestamptz
);
CREATE INDEX outbox_pending ON outbox (next_attempt_at) WHERE delivered_at IS NULL;
