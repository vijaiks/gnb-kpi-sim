#!/usr/bin/env bash
# Repair ClickHouse Kafka consumers that lost their partition assignment (state stuck or
# unassigned in kafka-consumers.sh, typically after a Kafka broker restart): DETACH TABLE and
# ATTACH TABLE of the Kafka engine table, which creates new consumers that rejoin the group and
# continue from the committed offsets. Delivery is at least once: a block written but not
# committed before the broker went away is read again; pm_1m, sim_runs and ran_events are
# ReplacingMergeTree (FINAL removes the copies), so verify-run counts stay exact.
# Without TABLES it re-attaches only the consumers that are stuck or unassigned (none: no-op),
# so it is safe to re-run. TABLES="pm_kafka sim_run_kafka ..." forces those.
# Every re-attach is recorded in default.ingest_repairs (migration 022): time, run, source,
# table, group, the state that triggered it (stuck | unassigned | forced) with lag and
# partitions; make verify-run and make pipeline-check list them for the run.
# Usage: kafka-reattach.sh <kube-context> <namespace> [table ...]
# Env: REATTACH_RUN_ID (run the repair is recorded for, default ''), REATTACH_SOURCE (default
#      manual; wait-ingested.sh sets wait-ingested), REATTACH_NOTE (free text),
#      REATTACH_POLL (seconds between checks after the re-attach, default 5; 12 checks)
set -euo pipefail

CONTEXT="$1"
NS="$2"
shift 2
K=(kubectl --context "$CONTEXT" -n "$NS")
DIR="$(dirname "$0")"
KNOWN=(pm_kafka sim_run_kafka ran_event_kafka topology_kafka rapp_action_kafka)

report="$("$DIR/kafka-consumers.sh" "$CONTEXT" "$NS")"
if [ $# -gt 0 ]; then
  tables=("$@")
else
  mapfile -t tables < <(awk -F'\t' '$7 == "stuck" || $7 == "unassigned" { print $2 }' <<<"$report")
fi
if [ ${#tables[@]} -eq 0 ]; then
  echo "no stuck or unassigned ClickHouse Kafka consumer; nothing to do"
  printf '%s\n' "$report" | column -t -s $'\t'
  exit 0
fi
for t in "${tables[@]}"; do
  if ! printf '%s\n' "${KNOWN[@]}" | grep -qx "$t"; then
    echo "unknown Kafka table: $t (one of: ${KNOWN[*]})" >&2
    exit 2
  fi
done

RUN_ID="${REATTACH_RUN_ID:-}"
SOURCE="${REATTACH_SOURCE:-manual}"
NOTE="${REATTACH_NOTE:-}"
if [ -n "$RUN_ID" ] && ! [[ "$RUN_ID" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$ ]]; then
  echo "invalid run id: $RUN_ID" >&2
  exit 2
fi
num() { if [[ "${1:-}" =~ ^[0-9]+$ ]]; then echo "$1"; else echo 0; fi; }
for t in "${tables[@]}"; do
  read -r g lag parts got state < <(awk -F'\t' -v t="$t" '$2 == t { print $1, $4, $5, $6, $7 }' <<<"$report")
  reason="$state"
  if [ $# -gt 0 ] && [ "$state" != stuck ] && [ "$state" != unassigned ]; then reason=forced; fi
  echo "re-attaching default.$t ($reason: lag ${lag:-?}, ${got:-?} of ${parts:-?} partitions held)"
  # shellcheck disable=SC2016  # $CLICKHOUSE_* must expand inside the pod, not locally
  "${K[@]}" exec -i clickhouse-0 -- \
    sh -c 'exec clickhouse-client --user "$CLICKHOUSE_USER" --password "$CLICKHOUSE_PASSWORD" "$@"' _ \
    --multiquery --param_run="$RUN_ID" --param_source="$SOURCE" --param_tbl="$t" \
    --param_grp="${g:-}" --param_reason="${reason:-unknown}" --param_lag="$(num "${lag:-}")" \
    --param_held="$(num "${got:-}")" --param_total="$(num "${parts:-}")" --param_note="$NOTE" \
    <<SQL
DETACH TABLE IF EXISTS default.$t;
ATTACH TABLE default.$t;
INSERT INTO default.ingest_repairs
SELECT now64(3), {run:String}, {source:String}, {tbl:String}, {grp:String}, {reason:String},
       {lag:UInt64}, {held:UInt32}, {total:UInt32}, {note:String};
SQL
done

# New consumers need a few seconds to join the group and get partitions. Only the tables
# re-attached here are waited for.
touched=" ${tables[*]} "
still_bad() { # $1: state(s) counted as bad
  awk -F'\t' -v t="$touched" -v bad="$1" \
    'index(t, " " $2 " ") && index(bad, " " $7 " ") { b = 1 } END { exit !b }' <<<"$report"
}
for _ in $(seq 1 12); do
  sleep "${REATTACH_POLL:-5}"
  report="$("$DIR/kafka-consumers.sh" "$CONTEXT" "$NS")"
  still_bad " stuck unassigned unknown " || break
done
printf '%s\n' "$report" | column -t -s $'\t'
if still_bad " stuck unassigned "; then
  echo "still not assigned after 60 s: check the Kafka broker (kubectl -n $NS get pods)" >&2
  exit 1
fi
