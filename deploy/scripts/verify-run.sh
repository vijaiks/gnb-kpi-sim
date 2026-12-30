#!/usr/bin/env bash
# PASS/FAIL check of one run's ingestion (exit 1 on any failure):
#   sim_runs status completed|stopped, pm_1m FINAL rows = rows the producer delivered,
#   no duplicate keys, a complete LDN x ROP grid, consumer lag 0 on every ClickHouse group
#   (a group whose ClickHouse Kafka table lost its partitions is named, with the repair),
#   no pm_kafka_errors rows for the run (parse or server errors), and the fault labels:
#   every fault / scenario event has a start and an end label (the end is the planned end, or
#   the stop time when truncated; fault_periods.label_status = 'ok'), and pm_1m active_faults
#   match the labels' target_dns and [start, end) exactly (fault_label_mismatch is empty).
# Errors whose payload has no run_id cannot be attributed; they are reported, not failed on.
# Consumer repairs of the run (re-attaches in default.ingest_repairs, automatic from
# make wait-ingested or make kafka-reattach RUN_ID=...) are listed, not failed on: delivery is at
# least once and FINAL removes copies, so the row checks above stay exact.
# A run with status interrupted (the simulator process ended mid-run) fails.
# Usage: verify-run.sh <kube-context> <namespace> <run-id>
set -euo pipefail

CONTEXT="$1"
NS="$2"
RUN_ID="$3"
if ! [[ "$RUN_ID" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$ ]]; then
  echo "invalid run id: $RUN_ID" >&2
  exit 2
fi
K=(kubectl --context "$CONTEXT" -n "$NS")

# shellcheck disable=SC2016  # $CLICKHOUSE_* must expand inside the pod, not locally
read -r status sim_rows rows_final unique_keys grid parse_err server_err unattributed \
  labelled bad_labels truncated missing_in_pm not_in_labels < <(
  "${K[@]}" exec -i clickhouse-0 -- \
    sh -c 'exec clickhouse-client --user "$CLICKHOUSE_USER" --password "$CLICKHOUSE_PASSWORD" "$@"' _ \
    --param_run="$RUN_ID" --format TSV <<'SQL'
SELECT
    (SELECT if(count() = 0, 'missing', any(status)) FROM default.sim_runs FINAL WHERE run_id = {run:String}),
    (SELECT sum(rows) FROM default.sim_runs FINAL WHERE run_id = {run:String}),
    (SELECT count() FROM default.pm_1m FINAL WHERE run_id = {run:String}),
    (SELECT count() FROM (SELECT 1 FROM default.pm_1m WHERE run_id = {run:String}
        GROUP BY run_id, meas_obj_class, meas_obj_ldn, begin_time)),
    (SELECT uniqExact(meas_obj_ldn) FROM default.pm_1m WHERE run_id = {run:String})
      * (SELECT uniqExact(begin_time) FROM default.pm_1m WHERE run_id = {run:String}),
    (SELECT countIf(error_class = 'parse') FROM default.pm_kafka_errors WHERE run_id = {run:String}),
    (SELECT countIf(error_class = 'server') FROM default.pm_kafka_errors WHERE run_id = {run:String}),
    (SELECT count() FROM default.pm_kafka_errors WHERE run_id = ''),
    (SELECT count() FROM default.fault_periods(run_id = {run:String},
        from = '1970-01-01 00:00:00', to = '2200-01-01 00:00:00')),
    (SELECT countIf(label_status != 'ok') FROM default.fault_periods(run_id = {run:String},
        from = '1970-01-01 00:00:00', to = '2200-01-01 00:00:00')),
    (SELECT countIf(truncated = 1) FROM default.fault_periods(run_id = {run:String},
        from = '1970-01-01 00:00:00', to = '2200-01-01 00:00:00')),
    (SELECT countIf(problem = 'missing_in_pm') FROM default.fault_label_mismatch(run_id = {run:String})),
    (SELECT countIf(problem = 'not_in_labels') FROM default.fault_label_mismatch(run_id = {run:String}))
SETTINGS optimize_aggregation_in_order = 1, max_threads = 4
SQL
)
consumers="$("$(dirname "$0")/kafka-consumers.sh" "$CONTEXT" "$NS")"
# shellcheck disable=SC2016  # $CLICKHOUSE_* must expand inside the pod, not locally
repairs="$("${K[@]}" exec -i clickhouse-0 -- \
  sh -c 'exec clickhouse-client --user "$CLICKHOUSE_USER" --password "$CLICKHOUSE_PASSWORD" "$@"' _ \
  --param_run="$RUN_ID" --format TSV <<'SQL'
SELECT formatDateTime(event_time, '%F %T'), source, kafka_table, reason, lag, partitions_held,
       partitions_total
FROM default.ingest_repairs WHERE run_id = {run:String} ORDER BY event_time
SQL
)"

fails=0
check() { # name, ok (0/1), detail
  if [ "$2" = 1 ]; then printf '  PASS  %-28s %s\n' "$1" "$3"; else printf '  FAIL  %-28s %s\n' "$1" "$3"; fails=$((fails + 1)); fi
}
ok() { if "$@"; then echo 1; else echo 0; fi; }
status_ok=0
case "$status" in completed | stopped) status_ok=1 ;; esac
errors=$((parse_err + server_err))
hint=""
[ "$server_err" != 0 ] && hint=" (server errors: make replay-errors)"

status_detail="$status"
[ "$status" = interrupted ] && status_detail="interrupted: the simulator process ended mid-run (rows up to its last report only); make drop-run and run it again"
echo "verify-run $RUN_ID"
check "sim_runs status" "$status_ok" "$status_detail"
check "rows FINAL = delivered" "$(ok test "$rows_final" = "$sim_rows")" "$rows_final / $sim_rows"
check "no duplicate keys" "$(ok test "$unique_keys" = "$rows_final")" "unique $unique_keys"
check "complete LDN x ROP grid" "$(ok test "$grid" = "$rows_final")" "grid $grid"
while IFS=$'\t' read -r g table _ l parts got state; do
  detail="$l ($state: $table holds $got of $parts partitions)"
  case "$state" in
    stuck | unassigned) detail="$detail; consumer lost its assignment, repair: make kafka-reattach" ;;
  esac
  check "lag $g" "$(ok test "$l" = 0)" "$detail"
  if [ "$state" = unassigned ]; then
    echo "  WARN  $g has lag 0 but $table holds $got of $parts partitions: new records will not be read (make kafka-reattach)"
  fi
done <<<"$consumers"
check "pm_kafka_errors for run" "$(ok test "$errors" = 0)" \
  "parse $parse_err, server $server_err$hint"
check "labels: start + end each" "$(ok test "$bad_labels" = 0)" \
  "$labelled faults/events, $bad_labels incomplete, $truncated truncated (see fault_periods)"
check "active_faults = labels" "$(ok test "$((missing_in_pm + not_in_labels))" = 0)" \
  "missing in pm_1m $missing_in_pm, not in labels $not_in_labels (see fault_label_mismatch)"
if [ -n "$repairs" ]; then
  printf '  INFO  %-28s %s\n' "consumer repairs" "$(wc -l <<<"$repairs") re-attach(es) during this run (ingest_repairs):"
  while IFS=$'\t' read -r t src table reason l held total; do
    printf '          %s UTC  %-13s %-18s %s: lag %s, %s of %s partitions held\n' \
      "$t" "$src" "$table" "$reason" "$l" "$held" "$total"
  done <<<"$repairs"
fi
if [ "$unattributed" != 0 ]; then
  echo "  WARN  $unattributed pm_kafka_errors row(s) without a run_id (see default.pm_kafka_error_counts)"
fi
if [ "$fails" -gt 0 ]; then
  echo "FAIL: $fails check(s) failed"
  exit 1
fi
echo "PASS"
