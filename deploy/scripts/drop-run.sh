#!/usr/bin/env bash
# Remove one run from ClickHouse (pm_1m partition, sim_runs row, ran_events labels) so its
# run_id can be reused. In Kafka mode the simulator never touches ClickHouse, so this is the
# consumer-side step.
#
# Refuses to drop while data of the run may still arrive: the run must be finished (sim_runs
# status completed, stopped or failed, i.e. its run_completed / run_stopped / run_failed record
# from sim.run.v1 has been ingested) and the lag of all three ClickHouse consumer groups must
# be 0. Otherwise it re-checks every POLL seconds up to TIMEOUT seconds, then refuses (exit 1)
# and says why. Records still in Kafka would otherwise land after the drop and resurrect part
# of the run.
# Usage: drop-run.sh <kube-context> <namespace> <run-id> [timeout-seconds (default 120)]
# Env: DROP_RUN_POLL (seconds between checks, default 5)
set -euo pipefail

CONTEXT="$1"
NS="$2"
RUN_ID="$3"
TIMEOUT="${4:-120}"
POLL="${DROP_RUN_POLL:-5}"
GROUPS_CH=(clickhouse-pm clickhouse-sim-run clickhouse-ran-event)
if ! [[ "$RUN_ID" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$ ]]; then
  echo "invalid run id: $RUN_ID" >&2
  exit 1
fi
if ! [[ "$TIMEOUT" =~ ^[0-9]+$ ]]; then
  echo "invalid timeout: $TIMEOUT" >&2
  exit 1
fi
K=(kubectl --context "$CONTEXT" -n "$NS")

ch() {
  # shellcheck disable=SC2016  # $CLICKHOUSE_* must expand inside the pod, not locally
  "${K[@]}" exec -i clickhouse-0 -- \
    sh -c 'exec clickhouse-client --user "$CLICKHOUSE_USER" --password "$CLICKHOUSE_PASSWORD" "$@"' _ \
    --param_run="$RUN_ID" "$@"
}

lag() { # total lag of a consumer group, or "unknown" when it cannot be read
  "${K[@]}" exec ran-kafka-dual-role-0 -c kafka -- bin/kafka-consumer-groups.sh \
    --bootstrap-server localhost:9092 --describe --group "$1" 2>/dev/null |
    awk '$6 ~ /^[0-9]+$/ {s += $6; n++} END {print (n ? s : "unknown")}'
}

deadline=$((SECONDS + TIMEOUT))
while :; do
  reasons=()
  status="$(ch --format TSV <<'SQL'
SELECT if(count() = 0, 'missing', any(status)) FROM default.sim_runs FINAL WHERE run_id = {run:String}
SQL
)"
  case "$status" in
    completed | stopped | failed) ;;
    *) reasons+=("run status is '$status' (needs completed, stopped or failed from sim.run.v1)") ;;
  esac
  for g in "${GROUPS_CH[@]}"; do
    l="$(lag "$g")"
    [ "$l" = 0 ] || reasons+=("consumer group $g lag $l (needs 0)")
  done
  [ ${#reasons[@]} -eq 0 ] && break
  if [ "$SECONDS" -ge "$deadline" ]; then
    echo "refused: not dropping run $RUN_ID after waiting ${TIMEOUT}s:" >&2
    printf '  - %s\n' "${reasons[@]}" >&2
    exit 1
  fi
  echo "waiting: ${reasons[*]}"
  sleep "$POLL"
done

ch <<'SQL'
ALTER TABLE default.pm_1m DROP PARTITION {run:String};
DELETE FROM default.sim_runs WHERE run_id = {run:String};
DELETE FROM default.ran_events WHERE run_id = {run:String};
SQL
echo "dropped run $RUN_ID from pm_1m, sim_runs and ran_events"
