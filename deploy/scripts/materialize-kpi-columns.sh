#!/usr/bin/env bash
# Store the KPI input columns (kpi__*, 007_kpi_views.sql) in the parts written before
# `make migrate` added them. Until then ClickHouse computes them from the maps on every read:
# the results are the same, but a KPI query on those runs is slower than with the old
# map-reading views (90-day run: 54 s instead of 34 s; 6 s once stored).
# Finds the runs (partitions) with a part that lacks a kpi__ column and rewrites only those,
# one mutation per run, then waits for it; runs written after the migration are skipped, so it
# is safe and cheap to re-run. About 70 s and +13 % disk per 90-day run (6.8 -> 7.8 GiB).
# Usage: materialize-kpi-columns.sh <kube-context> <namespace> [run-id (default: every run)]
set -euo pipefail

CONTEXT="$1"
NS="$2"
RUN_ID="${3:-}"
if [ -n "$RUN_ID" ] && ! [[ "$RUN_ID" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$ ]]; then
  echo "invalid run id: $RUN_ID" >&2
  exit 1
fi

ch() {
  # shellcheck disable=SC2016  # $CLICKHOUSE_* must expand inside the pod, not locally
  # no -i: the loop below reads the run list from stdin, which exec -i would consume
  kubectl --context "$CONTEXT" -n "$NS" exec clickhouse-0 -- \
    sh -c 'exec clickhouse-client --user "$CLICKHOUSE_USER" --password "$CLICKHOUSE_PASSWORD" "$@"' _ \
    --format TSVRaw "$@"
}

cols="$(ch --query "SELECT name FROM system.columns WHERE database = 'default'
  AND table = 'pm_1m' AND name LIKE 'kpi\\_\\_%' ORDER BY position")"
if [ -z "$cols" ]; then
  echo "no kpi__ columns on default.pm_1m: run make migrate first" >&2
  exit 1
fi
n="$(wc -l <<< "$cols")"
# partitions (= runs) with an active part that does not store every kpi__ column
runs="$(ch --param_run="$RUN_ID" --query "
  SELECT DISTINCT partition FROM (
    SELECT partition, name, countIf(column LIKE 'kpi\\_\\_%') AS stored
    FROM system.parts_columns
    WHERE database = 'default' AND table = 'pm_1m' AND active
      AND ({run:String} = '' OR partition = {run:String})
    GROUP BY partition, name)
  WHERE stored < $n ORDER BY partition")"
if [ -z "$runs" ]; then
  echo "every part of ${RUN_ID:-every run} already stores the $n KPI input columns"
  exit 0
fi
while read -r run; do
  cmds="$(while read -r c; do printf "MATERIALIZE COLUMN %s IN PARTITION '%s', " "$c" "$run"; done <<< "$cols")"
  echo "run $run: storing $n KPI input columns"
  # mutations_sync = 0: the mutation runs in the background and is polled below, so a long
  # rewrite does not depend on one kubectl exec staying open.
  ch --query "ALTER TABLE default.pm_1m ${cmds%, } SETTINGS mutations_sync = 0"
done <<< "$runs"
while true; do
  read -r count reason <<< "$(ch --query "SELECT count(), any(latest_fail_reason)
    FROM system.mutations WHERE database = 'default' AND table = 'pm_1m' AND NOT is_done
    AND command LIKE '%MATERIALIZE COLUMN kpi\\_\\_%'")"
  [ "$count" = "0" ] && break
  if [ -n "$reason" ]; then
    echo "mutation failed: $reason" >&2
    exit 1
  fi
  echo "  mutations running: $count"
  sleep 10
done
echo "done"
