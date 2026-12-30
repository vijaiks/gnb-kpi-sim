#!/usr/bin/env bash
# Wait until one run is fully ingested by ClickHouse: the run is finished (sim_runs status
# completed, stopped, failed or interrupted, i.e. its run_completed / run_stopped / run_failed /
# run_interrupted record from sim.run.v1 has been ingested) and the lag of every ClickHouse
# consumer group is 0.
# A consumer group whose ClickHouse Kafka table holds fewer partitions than the topic has
# (state stuck or unassigned in kafka-consumers.sh) would never catch up by waiting: after
# REATTACH_AFTER seconds in that state it is re-attached (kafka-reattach.sh, at most once per
# table per wait), and the repair is logged here and recorded in default.ingest_repairs for the
# run (make verify-run lists it). REATTACH=0 only names it, with the repair (make kafka-reattach).
# Re-checks every POLL seconds up to TIMEOUT seconds; then exits 1 and says why on stderr.
# Used by drop-run.sh (refuse to drop while data may still arrive) and e2e.sh (verify only
# after everything has landed).
# Usage: wait-ingested.sh <kube-context> <namespace> <run-id> [timeout-seconds (default 120)]
# Env: WAIT_POLL (seconds between checks, default 5; DROP_RUN_POLL is still honoured),
#      REATTACH (default 1), REATTACH_AFTER (seconds, default 30),
#      WAIT_ANY_STATUS=1 (skip the run-status check: drop-run.sh FORCE=1)
set -euo pipefail

CONTEXT="$1"
NS="$2"
RUN_ID="$3"
TIMEOUT="${4:-120}"
POLL="${WAIT_POLL:-${DROP_RUN_POLL:-5}}"
REATTACH="${REATTACH:-1}"
REATTACH_AFTER="${REATTACH_AFTER:-30}"
ANY_STATUS="${WAIT_ANY_STATUS:-0}"
DIR="$(dirname "$0")"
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

declare -A bad_since=() reattached=()
deadline=$((SECONDS + TIMEOUT))
while :; do
  reasons=()
  if [ "$ANY_STATUS" != 1 ]; then
    status="$(ch --format TSV <<'SQL'
SELECT if(count() = 0, 'missing', any(status)) FROM default.sim_runs FINAL WHERE run_id = {run:String}
SQL
)"
    case "$status" in
      completed | stopped | failed | interrupted) ;;
      *) reasons+=("run status is '$status' (needs completed, stopped, failed or interrupted from sim.run.v1)") ;;
    esac
  fi
  repair=()
  while IFS=$'\t' read -r g table _ l parts got state; do
    case "$state" in
      ok) unset "bad_since[$table]" ;;
      stuck | unassigned)
        : "${bad_since[$table]:=$SECONDS}"
        if [ "$REATTACH" != 0 ] && [ -z "${reattached[$table]:-}" ] &&
          [ $((SECONDS - bad_since[$table])) -ge "$REATTACH_AFTER" ]; then
          repair+=("$table")
          reattached[$table]=1
          echo "auto-reattach: consumer group $g is $state for $((SECONDS - bad_since[$table]))s (lag $l, $table holds $got of $parts partitions): re-attaching $table"
        fi
        reasons+=("consumer group $g is $state: lag $l, ClickHouse table $table holds $got of $parts partitions (repair: make kafka-reattach)") ;;
      *) unset "bad_since[$table]"; reasons+=("consumer group $g lag $l (needs 0)") ;;
    esac
  done < <("$DIR/kafka-consumers.sh" "$CONTEXT" "$NS")
  if [ ${#repair[@]} -gt 0 ]; then
    REATTACH_RUN_ID="$RUN_ID" REATTACH_SOURCE=wait-ingested \
      REATTACH_NOTE="after ${REATTACH_AFTER}s+ in that state" \
      "$DIR/kafka-reattach.sh" "$CONTEXT" "$NS" "${repair[@]}" ||
      echo "auto-reattach of ${repair[*]} did not restore all partitions (see above)" >&2
    continue
  fi
  [ ${#reasons[@]} -eq 0 ] && exit 0
  if [ "$SECONDS" -ge "$deadline" ]; then
    echo "run $RUN_ID not fully ingested after waiting ${TIMEOUT}s:" >&2
    printf '  - %s\n' "${reasons[@]}" >&2
    exit 1
  fi
  echo "waiting: ${reasons[*]}"
  sleep "$POLL"
done
