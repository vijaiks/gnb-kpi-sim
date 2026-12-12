#!/usr/bin/env bash
# Run tests/integration against the kind-dev ClickHouse (throwaway database gnb_it).
# The password is read from the cluster Secret into the environment, never onto a command line.
# Usage: test-integration.sh <kube-context> <namespace>
set -euo pipefail

CONTEXT="$1"
NS="$2"
PORT=18123
kubectl --context "$CONTEXT" -n "$NS" port-forward svc/clickhouse "$PORT:8123" >/dev/null 2>&1 &
PF=$!
trap 'kill $PF 2>/dev/null || true' EXIT
for _ in $(seq 30); do curl -fs "http://localhost:$PORT/ping" >/dev/null && break; sleep 1; done

CH_IT_PASSWORD="$(kubectl --context "$CONTEXT" -n "$NS" get secret clickhouse-auth \
  -o jsonpath='{.data.password}' | base64 -d)"
export CH_IT_PASSWORD CH_IT_HOST=localhost CH_IT_PORT="$PORT"
uv run --locked pytest -q -m clickhouse tests/integration
