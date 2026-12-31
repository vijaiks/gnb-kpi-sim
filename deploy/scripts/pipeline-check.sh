#!/usr/bin/env bash
# Phase 2 done check for one run (read-only except OPTIMIZE ... FINAL, which only merges parts):
# rows, FINAL rows, unique keys, expected rows, sim_runs entry, pm_kafka_errors, consumer lag,
# disk used by ClickHouse and Kafka.
# Usage: pipeline-check.sh <kube-context> <namespace> <run-id> [optimize]
set -euo pipefail

CONTEXT="$1"
NS="$2"
RUN_ID="$3"
OPTIMIZE="${4:-}"
if ! [[ "$RUN_ID" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$ ]]; then
  echo "invalid run id: $RUN_ID" >&2
  exit 1
fi
K=(kubectl --context "$CONTEXT" -n "$NS")
KAFKA_POD=ran-kafka-dual-role-0

ch() {
  # shellcheck disable=SC2016  # $CLICKHOUSE_* must expand inside the pod, not locally
  "${K[@]}" exec -i clickhouse-0 -- \
    sh -c 'exec clickhouse-client --user "$CLICKHOUSE_USER" --password "$CLICKHOUSE_PASSWORD" "$@"' _ \
    --param_run="$RUN_ID" "$@"
}

echo "== consumer lag (ran.pm.v1, group clickhouse-pm) =="
"${K[@]}" exec "$KAFKA_POD" -c kafka -- /opt/kafka/bin/kafka-consumer-groups.sh \
  --bootstrap-server localhost:9092 --describe --group clickhouse-pm 2>/dev/null |
  awk 'NR==1 || /ran.pm.v1/ {print} /ran.pm.v1/ {lag += $6} END {print "TOTAL LAG:", lag+0}'

echo "== ClickHouse Kafka consumers (state stuck/unassigned: make kafka-reattach) =="
"$(dirname "$0")/kafka-consumers.sh" "$CONTEXT" "$NS" | column -t -s $'\t'

if [ "$OPTIMIZE" = "optimize" ]; then
  echo "== OPTIMIZE TABLE pm_1m PARTITION '$RUN_ID' FINAL =="
  ch --query "OPTIMIZE TABLE default.pm_1m PARTITION {run:String} FINAL"
fi

echo "== pm_1m / sim_runs / errors =="
ch <<'SQL'
SELECT
    {run:String} AS checked_run,
    (SELECT count() FROM default.pm_1m WHERE run_id = {run:String}) AS rows_raw,
    (SELECT count() FROM default.pm_1m FINAL WHERE run_id = {run:String}) AS rows_final,
    -- distinct (run_id, meas_obj_ldn, begin_time): an in-order GROUP BY on the sort key streams
    -- in little memory (uniqExact over ~39M tuples exceeds the dev ClickHouse memory limit)
    (SELECT count() FROM (SELECT 1 FROM default.pm_1m WHERE run_id = {run:String}
        GROUP BY run_id, meas_obj_class, meas_obj_ldn, begin_time)) AS unique_keys,
    (SELECT uniqExact(meas_obj_ldn) FROM default.pm_1m WHERE run_id = {run:String})
      * (SELECT uniqExact(begin_time) FROM default.pm_1m WHERE run_id = {run:String}) AS expected_rows,
    (SELECT min(begin_time) FROM default.pm_1m WHERE run_id = {run:String}) AS first_rop,
    (SELECT max(begin_time) FROM default.pm_1m WHERE run_id = {run:String}) AS last_rop,
    (SELECT count() FROM default.pm_kafka_errors) AS pm_kafka_errors
SETTINGS optimize_aggregation_in_order = 1, max_threads = 4
FORMAT Vertical;

SELECT run_id, status, seed, config_hash, mode, speed, start_utc, days, rops, rows, event_time
FROM default.sim_runs FINAL
WHERE run_id = {run:String}
FORMAT Vertical;

-- consumer repairs during the run (make wait-ingested / make kafka-reattach RUN_ID=...)
SELECT event_time, source, kafka_table, reason, lag, partitions_held, partitions_total
FROM default.ingest_repairs
WHERE run_id = {run:String}
ORDER BY event_time
FORMAT PrettyCompactMonoBlock;

SELECT table, formatReadableSize(sum(bytes_on_disk)) AS on_disk, sum(rows) AS rows
FROM system.parts WHERE active AND database = 'default' GROUP BY table ORDER BY sum(bytes_on_disk) DESC
FORMAT PrettyCompactMonoBlock;
SQL

echo "== disk =="
echo -n "ClickHouse /var/lib/clickhouse: "
"${K[@]}" exec clickhouse-0 -- du -sh /var/lib/clickhouse | cut -f1
echo -n "Kafka log dirs:                 "
"${K[@]}" exec "$KAFKA_POD" -c kafka -- sh -c 'du -sh /var/lib/kafka/data-0 | cut -f1'
"${K[@]}" exec "$KAFKA_POD" -c kafka -- sh -c 'du -sh /var/lib/kafka/data-0/kafka-log*/ran.pm.v1-*' |
  awk '{n = split($2, p, "/"); print "  " p[n], $1}'
