#!/usr/bin/env bash
# Apply clickhouse/migrations/*.sql in filename order. Safe to re-run: each file is recorded in
# default.schema_migrations after it succeeds and is skipped on later runs.
# Usage: migrate.sh <kube-context> <namespace> <pod>
set -euo pipefail

CONTEXT="$1"
NS="$2"
POD="$3"
MIGRATIONS_DIR="$(cd "$(dirname "$0")/../.." && pwd)/clickhouse/migrations"

ch() {
  # Password comes from the pod's own env (set from the Secret); it never appears on this command line.
  # shellcheck disable=SC2016  # $CLICKHOUSE_* must expand inside the pod, not locally
  kubectl --context "$CONTEXT" -n "$NS" exec -i "$POD" -- \
    sh -c 'exec clickhouse-client --user "$CLICKHOUSE_USER" --password "$CLICKHOUSE_PASSWORD" "$@"' _ "$@"
}

ch --query "CREATE TABLE IF NOT EXISTS default.schema_migrations
  (version String, applied_at DateTime DEFAULT now())
  ENGINE = ReplacingMergeTree ORDER BY version"

shopt -s nullglob
files=("$MIGRATIONS_DIR"/*.sql)
if [ ${#files[@]} -eq 0 ]; then
  echo "no migrations found in $MIGRATIONS_DIR"
  exit 0
fi

for f in "${files[@]}"; do
  version="$(basename "$f")"
  applied="$(ch --query "SELECT count() FROM default.schema_migrations FINAL WHERE version = '${version}'")"
  if [ "$applied" != "0" ]; then
    echo "skip   $version (already applied)"
    continue
  fi
  echo "apply  $version"
  ch < "$f"
  ch --query "INSERT INTO default.schema_migrations (version) VALUES ('${version}')"
done
echo "migrations up to date"
