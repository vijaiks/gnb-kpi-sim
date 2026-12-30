#!/usr/bin/env bash
# Apply clickhouse/migrations/*.sql: first the hand-written files in filename order, then the
# generated ones (first line "-- GENERATED", from sim.tools.gen_sql) in filename order, so the
# generated views and columns always see the final tables (e.g. pm_1m after its rebuild in 012
# and the relation columns of 021). Safe to re-run: each file is recorded in
# default.schema_migrations (with its sha256) after it succeeds and is skipped on later runs.
# Generated files are repeatable: they only hold idempotent statements (CREATE OR REPLACE,
# ADD COLUMN IF NOT EXISTS) and are applied again whenever their content changes.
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

# Bookkeeping queries (idempotent: SELECTs and the ReplacingMergeTree insert below) get a
# timeout and retries: `kubectl exec` occasionally hangs before the command reaches the pod.
ch_quick() {
  local attempt
  for attempt in 1 2 3; do
    # shellcheck disable=SC2016  # $CLICKHOUSE_* must expand inside the pod, not locally
    if timeout 60 kubectl --context "$CONTEXT" -n "$NS" exec "$POD" -- \
      sh -c 'exec clickhouse-client --user "$CLICKHOUSE_USER" --password "$CLICKHOUSE_PASSWORD" "$@"' _ "$@"; then
      return 0
    fi
    echo "  (kubectl exec attempt $attempt failed or timed out; retrying)" >&2
  done
  return 1
}

ch_quick --query "CREATE TABLE IF NOT EXISTS default.schema_migrations
  (version String, applied_at DateTime DEFAULT now())
  ENGINE = ReplacingMergeTree ORDER BY version"
ch_quick --query "ALTER TABLE default.schema_migrations ADD COLUMN IF NOT EXISTS checksum String DEFAULT ''"

shopt -s nullglob
files=()
generated=()
for f in "$MIGRATIONS_DIR"/*.sql; do
  if head -n 1 "$f" | grep -q '^-- GENERATED'; then generated+=("$f"); else files+=("$f"); fi
done
files+=("${generated[@]}")
if [ ${#files[@]} -eq 0 ]; then
  echo "no migrations found in $MIGRATIONS_DIR"
  exit 0
fi

for f in "${files[@]}"; do
  version="$(basename "$f")"
  sum="$(sha256sum "$f" | cut -c1-64)"
  recorded="$(ch_quick --query "SELECT any(checksum) || ':' || toString(count())
    FROM default.schema_migrations FINAL WHERE version = '${version}'")"
  if head -n 1 "$f" | grep -q '^-- GENERATED'; then
    if [ "$recorded" = "${sum}:1" ]; then
      echo "skip   $version (generated, unchanged)"
      continue
    fi
    [ "${recorded##*:}" = "0" ] && echo "apply  $version" || echo "reapply $version (generated, changed)"
  else
    if [ "${recorded##*:}" != "0" ]; then
      echo "skip   $version (already applied)"
      continue
    fi
    echo "apply  $version"
  fi
  # SQL as an argument, not on stdin: `kubectl exec -i < file` intermittently hangs after the
  # file is sent (stdin EOF not propagated), which stalled migrate a few times.
  ch --multiquery --query "$(cat "$f")"
  ch_quick --query "INSERT INTO default.schema_migrations (version, checksum) VALUES ('${version}', '${sum}')"
done
echo "migrations up to date"
