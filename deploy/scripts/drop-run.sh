#!/usr/bin/env bash
# Remove one run from ClickHouse (pm_1m partition, sim_runs row, ran_events labels, topology,
# rapp_actions) so its
# run_id can be reused. In Kafka mode the simulator never touches ClickHouse, so this is the
# consumer-side step.
#
# Refuses to drop while data of the run may still arrive: the run must be finished (sim_runs
# status completed, stopped or failed, i.e. its run_completed / run_stopped / run_failed record
# from sim.run.v1 has been ingested) and the lag of every ClickHouse consumer group must
# be 0. Otherwise it re-checks every POLL seconds up to TIMEOUT seconds, then refuses (exit 1)
# and says why. Records still in Kafka would otherwise land after the drop and resurrect part
# of the run.
# The wait is deploy/scripts/wait-ingested.sh.
# Usage: drop-run.sh <kube-context> <namespace> <run-id> [timeout-seconds (default 120)]
# Env: DROP_RUN_POLL (seconds between checks, default 5)
set -euo pipefail

CONTEXT="$1"
NS="$2"
RUN_ID="$3"
TIMEOUT="${4:-120}"
if ! [[ "$RUN_ID" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$ ]]; then
  echo "invalid run id: $RUN_ID" >&2
  exit 1
fi
K=(kubectl --context "$CONTEXT" -n "$NS")

if ! "$(dirname "$0")/wait-ingested.sh" "$CONTEXT" "$NS" "$RUN_ID" "$TIMEOUT"; then
  echo "refused: not dropping run $RUN_ID" >&2
  exit 1
fi

# shellcheck disable=SC2016  # $CLICKHOUSE_* must expand inside the pod, not locally
"${K[@]}" exec -i clickhouse-0 -- \
  sh -c 'exec clickhouse-client --user "$CLICKHOUSE_USER" --password "$CLICKHOUSE_PASSWORD" "$@"' _ \
  --param_run="$RUN_ID" <<'SQL'
ALTER TABLE default.pm_1m DROP PARTITION {run:String};
DELETE FROM default.sim_runs WHERE run_id = {run:String};
DELETE FROM default.ran_events WHERE run_id = {run:String};
DELETE FROM default.topology WHERE run_id = {run:String};
DELETE FROM default.rapp_actions WHERE run_id = {run:String};
SQL
echo "dropped run $RUN_ID from pm_1m, sim_runs, ran_events, topology and rapp_actions"
