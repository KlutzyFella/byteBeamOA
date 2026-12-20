#!/usr/bin/env bash
# Stop the webhook receiver for OUTAGE_S seconds while alerts keep opening and closing,
# restart it, and show that every alert event arrived exactly once.
set -euo pipefail
cd "$(dirname "$0")/.."

OUTAGE_S="${OUTAGE_S:-120}"
DRAIN_S="${DRAIN_S:-45}"
PROJECT=fleetoutage
dc() { docker compose -p "$PROJECT" "$@"; }
sql() { dc exec -T db psql -U fleet -d fleet -tAc "$1"; }
received() { curl -s localhost:9000/events | python3 -c 'import json,sys; print(len(json.load(sys.stdin)))'; }

cleanup() { dc down -v >/dev/null 2>&1 || true; }
trap cleanup EXIT

cleanup
dc build
dc up -d --wait db api receiver
dc up -d simulator dispatcher
echo "warming up for 30s so some alerts are delivered normally"
sleep 30
echo "before outage: outbox=$(sql 'select count(*) from outbox') delivered=$(sql 'select count(*) from outbox where delivered_at is not null') receiver=$(received)"

echo "stopping receiver for ${OUTAGE_S}s"
dc stop receiver
sleep "$OUTAGE_S"
echo "during outage: pending=$(sql 'select count(*) from outbox where delivered_at is null') max_attempts=$(sql 'select max(attempts) from outbox')"
echo "dispatcher retries during the outage (last 5):"
dc logs dispatcher 2>&1 | grep -i retry | tail -5

echo "restarting receiver, draining for ${DRAIN_S}s"
dc start receiver
sleep "$DRAIN_S"

total=$(sql 'select count(*) from outbox')
pending=$(sql "select count(*) from outbox where delivered_at is null and next_attempt_at <> 'infinity'")
dead=$(sql "select count(*) from outbox where next_attempt_at = 'infinity'")
got=$(received)
dups=$(dc logs receiver 2>&1 | grep -c 'result=duplicate' || true)
echo
echo "outbox events:          $total"
echo "still pending:          $pending"
echo "dead-lettered:          $dead"
echo "receiver unique events: $got"
echo "duplicates dropped:     $dups"
echo "events retried:         $(sql 'select count(*) from outbox where attempts > 1')"

# The simulator keeps producing alerts while we drain, so allow events created in the last few seconds.
if [ "$pending" -le 2 ] && [ "$dead" -eq 0 ] && [ "$got" -ge $((total - pending)) ]; then
    echo "PASS  every event delivered once after a ${OUTAGE_S}s receiver outage"
else
    echo "FAIL"; exit 1
fi
