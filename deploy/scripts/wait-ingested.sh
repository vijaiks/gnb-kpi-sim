#!/usr/bin/env bash
# Wait until one run is fully ingested by ClickHouse: the run is finished (sim_runs status
# completed, stopped or failed, i.e. its run_completed / run_stopped / run_failed record from
# sim.run.v1 has been ingested) and the lag of all three ClickHouse consumer groups is 0.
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
  [ ${#reasons[@]} -eq 0 ] && exit 0
  if [ "$SECONDS" -ge "$deadline" ]; then
    echo "run $RUN_ID not fully ingested after waiting ${TIMEOUT}s:" >&2
    printf '  - %s\n' "${reasons[@]}" >&2
    exit 1
  fi
  echo "waiting: ${reasons[*]}"
  sleep "$POLL"
done
