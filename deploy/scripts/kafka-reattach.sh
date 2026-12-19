#!/usr/bin/env bash
# Repair ClickHouse Kafka consumers that lost their partition assignment (state stuck or
# unassigned in kafka-consumers.sh, typically after a Kafka broker restart): DETACH TABLE and
# ATTACH TABLE of the Kafka engine table, which creates new consumers that rejoin the group and
# continue from the committed offsets. Delivery is at least once: a block written but not
# committed before the broker went away is read again; pm_1m, sim_runs and ran_events are
# ReplacingMergeTree (FINAL removes the copies), so verify-run counts stay exact.
# Without TABLES it re-attaches only the consumers that are stuck or unassigned (none: no-op),
# so it is safe to re-run. TABLES="pm_kafka sim_run_kafka ..." forces those.
# Usage: kafka-reattach.sh <kube-context> <namespace> [table ...]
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

for t in "${tables[@]}"; do
  echo "re-attaching default.$t"
  # shellcheck disable=SC2016  # $CLICKHOUSE_* must expand inside the pod, not locally
  "${K[@]}" exec -i clickhouse-0 -- \
    sh -c 'exec clickhouse-client --user "$CLICKHOUSE_USER" --password "$CLICKHOUSE_PASSWORD" --multiquery' \
    <<SQL
DETACH TABLE IF EXISTS default.$t;
ATTACH TABLE default.$t;
SQL
done

# New consumers need a few seconds to join the group and get partitions.
for _ in $(seq 1 12); do
  sleep 5
  report="$("$DIR/kafka-consumers.sh" "$CONTEXT" "$NS")"
  if ! awk -F'\t' '$7 == "stuck" || $7 == "unassigned" || $7 == "unknown" { bad = 1 } END { exit !bad }' <<<"$report"; then
    break
  fi
done
printf '%s\n' "$report" | column -t -s $'\t'
if awk -F'\t' '$7 == "stuck" || $7 == "unassigned" { bad = 1 } END { exit !bad }' <<<"$report"; then
  echo "still not assigned after 60 s: check the Kafka broker (kubectl -n $NS get pods)" >&2
  exit 1
fi
