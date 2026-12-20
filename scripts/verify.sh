#!/usr/bin/env bash
# Bring up the whole stack with short timeouts, let the simulator run, then assert every scenario.
# bus-017 goes silent after SILENT_AFTER_S and should be offline OFFLINE_AFTER_S later.
set -euo pipefail
cd "$(dirname "$0")/.."

export SILENT_AFTER_S="${SILENT_AFTER_S:-20}"
export OFFLINE_AFTER_S="${OFFLINE_AFTER_S:-30}"
RUN_S="${RUN_S:-75}"
PROJECT=fleetverify

cleanup() { docker compose -p "$PROJECT" down -v >/dev/null 2>&1 || true; }
trap cleanup EXIT

cleanup
docker compose -p "$PROJECT" build
docker compose -p "$PROJECT" up -d --wait db api
docker compose -p "$PROJECT" up -d simulator
echo "simulator running; waiting ${RUN_S}s (bus-017 silent after ${SILENT_AFTER_S}s, offline after ${OFFLINE_AFTER_S}s more)"
sleep "$RUN_S"
python3 scripts/check.py http://localhost:8000
