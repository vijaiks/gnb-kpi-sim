#!/usr/bin/env bash
# Remove one run from ClickHouse (pm_1m partition, sim_runs row, ran_events labels) so its
# run_id can be reused.
# In Kafka mode the simulator never touches ClickHouse, so this is the consumer-side step.
# Usage: drop-run.sh <kube-context> <namespace> <run-id>
set -euo pipefail

CONTEXT="$1"
NS="$2"
RUN_ID="$3"
if ! [[ "$RUN_ID" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$ ]]; then
  echo "invalid run id: $RUN_ID" >&2
  exit 1
fi
# shellcheck disable=SC2016  # $CLICKHOUSE_* must expand inside the pod, not locally
kubectl --context "$CONTEXT" -n "$NS" exec -i clickhouse-0 -- \
  sh -c 'exec clickhouse-client --user "$CLICKHOUSE_USER" --password "$CLICKHOUSE_PASSWORD" "$@"' _ \
  --param_run="$RUN_ID" <<'SQL'
ALTER TABLE default.pm_1m DROP PARTITION {run:String};
DELETE FROM default.sim_runs WHERE run_id = {run:String};
DELETE FROM default.ran_events WHERE run_id = {run:String};
SQL
echo "dropped run $RUN_ID from pm_1m, sim_runs and ran_events"
