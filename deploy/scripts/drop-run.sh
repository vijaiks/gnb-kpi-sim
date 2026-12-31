#!/usr/bin/env bash
# Remove one run from ClickHouse (pm_1m partition, sim_runs row, ran_events labels, topology,
# rapp_actions, ingest_repairs) so its
# run_id can be reused. In Kafka mode the simulator never touches ClickHouse, so this is the
# consumer-side step.
#
# Refuses to drop while data of the run may still arrive: the run must be finished (sim_runs
# status completed, stopped, failed or interrupted, i.e. its final record from sim.run.v1 has
# been ingested) and the lag of every ClickHouse consumer group must be 0. Otherwise it re-checks every POLL seconds up to TIMEOUT seconds, then refuses (exit 1)
# and says why. Records still in Kafka would otherwise land after the drop and resurrect part
# of the run.
# The wait is deploy/scripts/wait-ingested.sh.
# FORCE=1 is for a run left `running` with no final record (from before the simulator service
# marked such runs interrupted, or from a backfill Job that was killed). It skips the run-status
# check only: lag 0 on every consumer group is still required, and it refuses while the
# simulator service is running that run (or its status cannot be read).
# Usage: drop-run.sh <kube-context> <namespace> <run-id> [timeout-seconds (default 120)]
# Env: DROP_RUN_POLL (seconds between checks, default 5), FORCE (default 0),
#      SIM_NS (namespace of the simulator service, default sim)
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
FORCE="${FORCE:-0}"

if [ "$FORCE" = 1 ]; then
  sim_ns="${SIM_NS:-sim}"
  if ! sim_status="$(kubectl --context "$CONTEXT" -n "$sim_ns" exec deploy/sim -- \
    python -m sim.api.client status 2>/dev/null)"; then
    echo "refused: FORCE=1 needs the simulator status (namespace $sim_ns) to make sure it is not running $RUN_ID" >&2
    exit 1
  fi
  read -r sim_state sim_run < <(python3 -c 'import json, sys
d = json.load(sys.stdin)
print(d.get("state", ""), d.get("run_id", "") or "-")' <<<"$sim_status")
  case "$sim_state" in
    running | stopping)
      if [ "$sim_run" = "$RUN_ID" ]; then
        echo "refused: the simulator is running $RUN_ID ($sim_state); stop it first (make sim-ctl ARGS=stop)" >&2
        exit 1
      fi ;;
  esac
  echo "FORCE=1: not checking the status of $RUN_ID in sim_runs (simulator: $sim_state, run ${sim_run}); lag 0 still required"
  export WAIT_ANY_STATUS=1
fi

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
DELETE FROM default.ingest_repairs WHERE run_id = {run:String};
SQL
echo "dropped run $RUN_ID from pm_1m, sim_runs, ran_events, topology, rapp_actions and ingest_repairs"
