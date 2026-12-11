#!/usr/bin/env bash
# Report row count, expected count and table checksum for one run in pm_1m, and the run's
# sim_runs entry (seed, config hash). Read-only.
# Usage: pm-check.sh <kube-context> <ch-namespace> <run-id>
set -euo pipefail

CONTEXT="$1"
NS="$2"
RUN_ID="$3"
if ! [[ "$RUN_ID" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$ ]]; then
  echo "invalid run id: $RUN_ID" >&2
  exit 1
fi

# shellcheck disable=SC2016  # $CLICKHOUSE_* must expand inside the pod, not locally
kubectl --context "$CONTEXT" -n "$NS" exec -i clickhouse-0 -- \
  sh -c 'exec clickhouse-client --user "$CLICKHOUSE_USER" --password "$CLICKHOUSE_PASSWORD" "$@"' _ \
  --param_run="$RUN_ID" <<'SQL'
-- Never alias anything as a real column name (e.g. run_id): ClickHouse would use the alias in
-- WHERE and the filter would silently match every run.
SELECT
    {run:String} AS checked_run,
    count() AS rows,
    uniqExact(meas_obj_ldn) AS objects,
    uniqExact(begin_time) AS rops,
    objects * rops AS expected_rows,
    uniqExact(meas_obj_ldn, begin_time) AS unique_keys,
    -- groupBitXor cancels identical duplicate rows, so completeness also requires unique keys
    rows = expected_rows AND unique_keys = rows AS complete,
    min(begin_time) AS first_rop,
    max(begin_time) AS last_rop,
    groupBitXor(cityHash64(*)) AS checksum
FROM default.pm_1m
WHERE run_id = {run:String}
FORMAT Vertical;

SELECT run_id, seed, config_hash, schema_version, scenario_id, start_utc, days, rows, finished_at
FROM default.sim_runs FINAL
WHERE run_id = {run:String}
FORMAT Vertical;
SQL
