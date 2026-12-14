#!/usr/bin/env bash
# Register the record schemas in Apicurio (group gnb-kpi-sim, artifact <topic>-value). Safe to
# re-run: an unchanged schema is found, a changed one becomes a new version (FIND_OR_CREATE_VERSION).
# Usage: register-schemas.sh <kube-context> <namespace>
set -euo pipefail

CONTEXT="$1"
NS="$2"
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
PORT=18080
GROUP=gnb-kpi-sim

kubectl --context "$CONTEXT" -n "$NS" rollout status deploy/apicurio-registry --timeout=300s >/dev/null
kubectl --context "$CONTEXT" -n "$NS" port-forward svc/apicurio-registry "$PORT:8080" >/dev/null 2>&1 &
PF=$!
trap 'kill $PF 2>/dev/null || true' EXIT
for _ in $(seq 30); do curl -fs "http://localhost:$PORT/apis/registry/v3/system/info" >/dev/null && break; sleep 1; done

register() {
  local artifact="$1" file="$2"
  python3 - "$artifact" "$file" <<'PY' |
import json, sys
artifact, path = sys.argv[1], sys.argv[2]
content = open(path, encoding="utf-8").read()
json.loads(content)  # must be valid JSON
print(json.dumps({
    "artifactId": artifact,
    "artifactType": "JSON",
    "firstVersion": {"content": {"content": content, "contentType": "application/json"}},
}))
PY
  curl -fsS -X POST -H 'Content-Type: application/json' --data-binary @- \
    "http://localhost:$PORT/apis/registry/v3/groups/$GROUP/artifacts?ifExists=FIND_OR_CREATE_VERSION" |
    python3 -c '
import json, sys
d = json.load(sys.stdin)
v = d.get("version", d)
print("registered %s/%s version %s (globalId %s)"
      % (v.get("groupId"), v.get("artifactId"), v.get("version"), v.get("globalId")))
'
}

register ran.pm.v1-value "$ROOT/schemas/pm-record.schema.json"
register ran.topology.v1-value "$ROOT/schemas/topology-record.schema.json"
register sim.run.v1-value "$ROOT/schemas/run-event.schema.json"
