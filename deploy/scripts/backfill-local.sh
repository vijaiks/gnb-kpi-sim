#!/usr/bin/env bash
# Run the backfill on this machine against the in-cluster ClickHouse via a temporary port-forward.
# The password is read from the cluster Secret into the environment (never on a command line).
# Usage: backfill-local.sh <kube-context> <ch-namespace> <days> <run-id> <validate>
set -euo pipefail

CONTEXT="$1"
NS="$2"
DAYS="$3"
RUN_ID="$4"
VALIDATE="$5"
LOCAL_PORT="${CH_LOCAL_PORT:-18123}"

kubectl --context "$CONTEXT" -n "$NS" port-forward svc/clickhouse "${LOCAL_PORT}:8123" >/dev/null 2>&1 &
PF_PID=$!
trap 'kill $PF_PID 2>/dev/null || true' EXIT

for _ in $(seq 1 30); do
  curl -fsS "http://127.0.0.1:${LOCAL_PORT}/ping" >/dev/null 2>&1 && break
  sleep 1
done

CLICKHOUSE_PASSWORD="$(kubectl --context "$CONTEXT" -n "$NS" get secret clickhouse-auth \
  -o jsonpath='{.data.password}' | base64 -d)"
export CLICKHOUSE_PASSWORD
export CLICKHOUSE_HOST=127.0.0.1 CLICKHOUSE_PORT="$LOCAL_PORT" CLICKHOUSE_USER=default

uv run --locked python -m sim.run --config config/scenario-1.v2.json --mode backfill \
  --days "$DAYS" --run-id "$RUN_ID" --validate "$VALIDATE"
