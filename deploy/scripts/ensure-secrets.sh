#!/usr/bin/env bash
# Create the namespaces and the dev Secrets if they do not exist yet. Safe to re-run:
# existing Secrets are left unchanged. Passwords are random and only ever stored in the cluster.
# Usage: ensure-secrets.sh <kube-context> <clickhouse-ns> <grafana-ns> [<consumer-ns> ...]
#   Every namespace after the ClickHouse one gets a synced copy of clickhouse-auth and redis-auth
#   (Redis runs in the ClickHouse namespace, "data").
set -euo pipefail

CONTEXT="$1"
CH_NS="$2"
OBS_NS="$3"
shift 2
CONSUMER_NS=("$@") # grafana-ns plus any extra namespaces (e.g. sim)
K=(kubectl --context "$CONTEXT")

rand() { python3 -c 'import secrets; print(secrets.token_urlsafe(24))'; }

for ns in "$CH_NS" "${CONSUMER_NS[@]}"; do
  "${K[@]}" create namespace "$ns" --dry-run=client -o yaml | "${K[@]}" apply -f - >/dev/null
done

has_secret() { "${K[@]}" -n "$1" get secret "$2" >/dev/null 2>&1; }

# Secret values are piped as a manifest on stdin, so they never appear in process arguments.
apply_secret() {
  local ns="$1" name="$2"
  shift 2
  {
    printf 'apiVersion: v1\nkind: Secret\nmetadata:\n  name: %s\n  namespace: %s\n' "$name" "$ns"
    printf 'type: Opaque\nstringData:\n'
    while [ $# -gt 0 ]; do printf '  %s: "%s"\n' "$1" "$2"; shift 2; done
  } | "${K[@]}" apply -f - >/dev/null
}

if has_secret "$CH_NS" clickhouse-auth; then
  echo "keep   $CH_NS/clickhouse-auth"
else
  apply_secret "$CH_NS" clickhouse-auth password "$(rand)"
  echo "create $CH_NS/clickhouse-auth"
fi

# Consumers (Grafana datasource, simulator Job) need the same password in their own namespace.
CH_PASS="$("${K[@]}" -n "$CH_NS" get secret clickhouse-auth -o jsonpath='{.data.password}' | base64 -d)"
for ns in "${CONSUMER_NS[@]}"; do
  apply_secret "$ns" clickhouse-auth password "$CH_PASS"
  echo "sync   $ns/clickhouse-auth"
done

# Read-only ClickHouse user of the data API (deploy/helm/clickhouse dataApiUser); the data API
# runs in the ClickHouse namespace, so the Secret is not copied anywhere else.
if has_secret "$CH_NS" clickhouse-data-api-auth; then
  echo "keep   $CH_NS/clickhouse-data-api-auth"
else
  apply_secret "$CH_NS" clickhouse-data-api-auth password "$(rand)"
  echo "create $CH_NS/clickhouse-data-api-auth"
fi

if has_secret "$OBS_NS" grafana-admin; then
  echo "keep   $OBS_NS/grafana-admin"
else
  apply_secret "$OBS_NS" grafana-admin admin-user admin admin-password "$(rand)"
  echo "create $OBS_NS/grafana-admin"
fi

if has_secret "$CH_NS" redis-auth; then
  echo "keep   $CH_NS/redis-auth"
else
  apply_secret "$CH_NS" redis-auth password "$(rand)"
  echo "create $CH_NS/redis-auth"
fi
REDIS_PASS="$("${K[@]}" -n "$CH_NS" get secret redis-auth -o jsonpath='{.data.password}' | base64 -d)"
for ns in "${CONSUMER_NS[@]}"; do
  apply_secret "$ns" redis-auth password "$REDIS_PASS"
  echo "sync   $ns/redis-auth"
done
