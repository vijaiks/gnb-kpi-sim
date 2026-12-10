#!/usr/bin/env bash
# Report row count, expected count and table checksum for one run in pm_1m (read-only).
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
SELECT
    {run:String} AS run_id,
    count() AS rows,
    uniqExact(meas_obj_ldn) AS objects,
    uniqExact(begin_time) AS rops,
    objects * rops AS expected_rows,
    rows = expected_rows AS complete,
    min(begin_time) AS first_rop,
    max(begin_time) AS last_rop,
    groupBitXor(cityHash64(*)) AS checksum
FROM default.pm_1m
WHERE run_id = {run:String}
FORMAT Vertical;
SQL
