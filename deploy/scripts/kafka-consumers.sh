#!/usr/bin/env bash
# State of the ClickHouse Kafka consumers, one tab-separated line per consumer group:
#   group  kafka_table  topic  lag  partitions  assigned  state
# lag and partitions come from Kafka (kafka-consumer-groups.sh --describe: committed offsets of
# the group; partitions = partitions the group has offsets for; a partition that has never held a
# record shows no committed offset and log end 0, and counts as lag 0), assigned from ClickHouse
# (system.kafka_consumers: partitions the Kafka table's live consumers hold right now; a row with
# an empty consumer_id is a consumer whose handle is gone, and its last assignment is stale:
# seen after a broker restart under load, ClickHouse 26.8). state:
#   ok           lag 0 and every partition assigned
#   catching-up  lag > 0, every partition assigned (normal while a run is being ingested)
#   stuck        lag > 0 and ClickHouse holds fewer partitions than the topic has: nothing will
#                be read. Seen after a broker restart: the consumer keeps polling with no
#                assignment. Repair: make kafka-reattach (DETACH/ATTACH of the Kafka table)
#   unassigned   lag 0 but partitions missing: the next records will not be read (same repair)
#   unknown      Kafka or ClickHouse could not be read
# Used by wait-ingested.sh, verify-run.sh and kafka-reattach.sh. Always exits 0 when it printed.
# Usage: kafka-consumers.sh <kube-context> <namespace>
set -euo pipefail

CONTEXT="$1"
NS="$2"
K=(kubectl --context "$CONTEXT" -n "$NS")
# group, Kafka engine table (database default), topic; as in clickhouse/migrations 008, 009, 014,
# 017, 018
CONSUMERS=(
  "clickhouse-pm pm_kafka ran.pm.v1"
  "clickhouse-sim-run sim_run_kafka sim.run.v1"
  "clickhouse-ran-event ran_event_kafka ran.event.v1"
  "clickhouse-topology topology_kafka ran.topology.v1"
  "clickhouse-rapp-action rapp_action_kafka rapp.action.v1"
)

group_args=()
for c in "${CONSUMERS[@]}"; do
  read -r g _ _ <<<"$c"
  group_args+=(--group "$g")
done
# GROUP TOPIC PARTITION CURRENT-OFFSET LOG-END-OFFSET LAG CONSUMER-ID HOST CLIENT-ID
describe="$("${K[@]}" exec ran-kafka-dual-role-0 -c kafka -- bin/kafka-consumer-groups.sh \
  --bootstrap-server localhost:9092 --describe "${group_args[@]}" 2>/dev/null || true)"
# shellcheck disable=SC2016  # $CLICKHOUSE_* must expand inside the pod, not locally
assigned="$("${K[@]}" exec -i clickhouse-0 -- \
  sh -c 'exec clickhouse-client --user "$CLICKHOUSE_USER" --password "$CLICKHOUSE_PASSWORD" "$@"' _ \
  --format TSV 2>/dev/null <<'SQL' || true
SELECT table, sumIf(length(assignments.partition_id), consumer_id != '')
FROM system.kafka_consumers WHERE database = 'default' GROUP BY table
SQL
)"

for c in "${CONSUMERS[@]}"; do
  read -r g table topic <<<"$c"
  read -r lag parts < <(awk -v g="$g" -v t="$topic" '
    $1 == g && $2 == t && $3 ~ /^[0-9]+$/ {
      n++
      if ($6 ~ /^[0-9]+$/) s += $6
      else if ($4 == "-" && $5 == "0") s += 0  # empty partition, nothing committed yet: no lag
      else bad = 1
    }
    END { if (!n || bad) print "unknown", n + 0; else print s, n }' <<<"$describe")
  got="$(awk -v t="$table" '$1 == t { print $2 }' <<<"$assigned")"
  if [ -z "$got" ]; then # no consumer row: table detached (0), or ClickHouse not readable
    if [ -n "$assigned" ]; then got=0; else got=unknown; fi
  fi
  if [ "$lag" = unknown ] || [ "$got" = unknown ] || [ "$parts" = 0 ]; then
    state=unknown
  elif [ "$got" -lt "$parts" ]; then
    if [ "$lag" -gt 0 ]; then state=stuck; else state=unassigned; fi
  elif [ "$lag" -gt 0 ]; then
    state=catching-up
  else
    state=ok
  fi
  printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\n' "$g" "$table" "$topic" "$lag" "$parts" "$got" "$state"
done
