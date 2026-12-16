#!/usr/bin/env bash
# Wait until one run is fully ingested by ClickHouse: the run is finished (sim_runs status
# completed, stopped or failed, i.e. its run_completed / run_stopped / run_failed record from
# sim.run.v1 has been ingested) and the lag of all three ClickHouse consumer groups is 0.
# A consumer group that has lag but whose ClickHouse Kafka table holds no (or not all) partitions
# is named as stuck, with the repair (make kafka-reattach): it would never catch up by waiting.
# Re-checks every POLL seconds up to TIMEOUT seconds; then exits 1 and says why on stderr.
# Used by drop-run.sh (refuse to drop while data may still arrive) and e2e.sh (verify only
# after everything has landed).
# Usage: wait-ingested.sh <kube-context> <namespace> <run-id> [timeout-seconds (default 120)]
# Env: WAIT_POLL (seconds between checks, default 5; DROP_RUN_POLL is still honoured)
set -euo pipefail

CONTEXT="$1"
NS="$2"
RUN_ID="$3"
TIMEOUT="${4:-120}"
POLL="${WAIT_POLL:-${DROP_RUN_POLL:-5}}"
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
  while IFS=$'\t' read -r g table _ l parts got state; do
    case "$state" in
      ok) ;;
      stuck | unassigned)
        reasons+=("consumer group $g is $state: lag $l, ClickHouse table $table holds $got of $parts partitions (repair: make kafka-reattach)") ;;
      *) reasons+=("consumer group $g lag $l (needs 0)") ;;
    esac
  done < <("$(dirname "$0")/kafka-consumers.sh" "$CONTEXT" "$NS")
  [ ${#reasons[@]} -eq 0 ] && exit 0
  if [ "$SECONDS" -ge "$deadline" ]; then
    echo "run $RUN_ID not fully ingested after waiting ${TIMEOUT}s:" >&2
    printf '  - %s\n' "${reasons[@]}" >&2
    exit 1
  fi
  echo "waiting: ${reasons[*]}"
  sleep "$POLL"
done
