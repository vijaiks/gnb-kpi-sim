#!/usr/bin/env bash
# Register the record schemas in Apicurio (schemas/registry.json: group gnb-kpi-sim, artifact
# <topic>-value, explicit versions) and enable BACKWARD compatibility on every artifact. Safe to
# re-run: registered versions are verified, missing ones created, the rule set again.
# Usage: register-schemas.sh <kube-context> <namespace>
set -euo pipefail

CONTEXT="$1"
NS="$2"
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
PORT=18080

kubectl --context "$CONTEXT" -n "$NS" rollout status deploy/apicurio-registry --timeout=300s >/dev/null
kubectl --context "$CONTEXT" -n "$NS" port-forward svc/apicurio-registry "$PORT:8080" >/dev/null 2>&1 &
PF=$!
trap 'kill $PF 2>/dev/null || true' EXIT
for _ in $(seq 30); do curl -fs "http://localhost:$PORT/apis/registry/v3/system/info" >/dev/null && break; sleep 1; done

# Register the versions of schemas/registry.json (strict: a registered version must be unchanged),
# then enable the manifest's compatibility rule (BACKWARD) on every artifact.
cd "$ROOT"
uv run --locked python -m sim.tools.schema_registry register --url "http://localhost:$PORT" --rules
