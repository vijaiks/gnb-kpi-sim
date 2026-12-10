#!/usr/bin/env bash
# Phase 0 "done when": Grafana can query a test table in ClickHouse.
# Port-forwards Grafana, checks datasource health, then runs a query through Grafana's /api/ds/query.
# Read-only; safe to re-run. Usage: verify-dev.sh <kube-context> <namespace> <grafana-service>
set -euo pipefail

CONTEXT="$1"
NS="$2"
SVC="$3"
LOCAL_PORT="${GRAFANA_LOCAL_PORT:-13000}"
BASE="http://127.0.0.1:${LOCAL_PORT}"

# Admin credentials are read from the cluster Secret, not from the environment or the command line.
secret() {
  kubectl --context "$CONTEXT" -n "$NS" get secret grafana-admin -o "jsonpath={.data.$1}" | base64 -d
}
GF_USER="$(secret admin-user)"
GF_PASS="$(secret admin-password)"
CURL=(curl -fsS -u "${GF_USER}:${GF_PASS}" -H "Content-Type: application/json")

kubectl --context "$CONTEXT" -n "$NS" port-forward "svc/${SVC}" "${LOCAL_PORT}:80" >/dev/null 2>&1 &
PF_PID=$!
trap 'kill $PF_PID 2>/dev/null || true' EXIT

for _ in $(seq 1 30); do
  curl -fsS "${BASE}/api/health" >/dev/null 2>&1 && break
  sleep 1
done

echo "1/4 Grafana health"
curl -fsS "${BASE}/api/health"
echo

echo "2/4 ClickHouse datasource health"
"${CURL[@]}" "${BASE}/api/datasources/uid/clickhouse/health"
echo

echo "3/4 Query default.smoke_test through Grafana"
QUERY='{
  "from": "now-1h", "to": "now",
  "queries": [{
    "refId": "A",
    "datasource": {"type": "grafana-clickhouse-datasource", "uid": "clickhouse"},
    "editorType": "sql", "format": 1, "queryType": "table",
    "rawSql": "SELECT count() AS n FROM default.smoke_test FINAL"
  }]
}'
RESPONSE="$("${CURL[@]}" -X POST "${BASE}/api/ds/query" -d "$QUERY")"

python3 - "$RESPONSE" <<'PY'
import json
import sys

resp = json.loads(sys.argv[1])
result = resp["results"]["A"]
if "error" in result:
    sys.exit(f"FAIL: Grafana query error: {result['error']}")
n = result["frames"][0]["data"]["values"][0][0]
if n <= 0:
    sys.exit(f"FAIL: smoke_test returned {n} rows")
print(f"PASS: Grafana queried ClickHouse, smoke_test has {n} rows")
PY

echo "4/4 Provisioned dashboard"
"${CURL[@]}" "${BASE}/api/dashboards/uid/gnb-pm-overview" >/dev/null
echo "PASS: dashboard gnb-pm-overview is provisioned"
