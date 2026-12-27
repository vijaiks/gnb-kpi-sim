#!/usr/bin/env bash
# Write a run's action log: its control_result records (the simulator's answers to control
# requests) as JSON lines in decision order, the input of `python -m sim.run --actions LOG`
# (ASSUMPTIONS.md A8). Refuses while records may still arrive (wait-ingested.sh).
# Usage: action-log.sh <kube-context> <namespace> <run-id> <out-file> [timeout-seconds]
set -euo pipefail

CONTEXT="$1"
NS="$2"
RUN_ID="$3"
OUT="$4"
TIMEOUT="${5:-120}"
if ! [[ "$RUN_ID" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$ ]]; then
  echo "invalid run id: $RUN_ID" >&2
  exit 1
fi

if ! "$(dirname "$0")/wait-ingested.sh" "$CONTEXT" "$NS" "$RUN_ID" "$TIMEOUT"; then
  echo "refused: run $RUN_ID may still receive records" >&2
  exit 1
fi

mkdir -p "$(dirname "$OUT")"
tmp="$(mktemp)"
trap 'rm -f "$tmp"' EXIT
# shellcheck disable=SC2016  # $CLICKHOUSE_* must expand inside the pod, not locally
kubectl --context "$CONTEXT" -n "$NS" exec -i clickhouse-0 -- \
  sh -c 'exec clickhouse-client --user "$CLICKHOUSE_USER" --password "$CLICKHOUSE_PASSWORD" "$@"' _ \
  --param_run="$RUN_ID" --output_format_json_named_tuples_as_objects=1 >"$tmp" <<'SQL'
SELECT
    record_type, action_id, action_type, run_id, rapp_id, rapp_version, producer,
    target_dn, cell_id, gnb_id, episode_id,
    formatDateTime(data_time, '%Y-%m-%dT%H:%i:%SZ', 'UTC') AS data_time,
    formatDateTime(published_at, '%Y-%m-%dT%H:%i:%S.%fZ', 'UTC') AS published_at,
    status,
    if(effective_rop IS NULL, NULL,
       formatDateTime(assumeNotNull(effective_rop), '%Y-%m-%dT%H:%i:%SZ', 'UTC')) AS effective_rop,
    nullIf(reject_reason, '') AS reject_reason,
    reason
FROM default.rapp_actions FINAL
WHERE run_id = {run:String} AND record_type = 'control_result'
ORDER BY published_at, action_id
FORMAT JSONEachRow
SQL
mv "$tmp" "$OUT"
trap - EXIT
echo "$(wc -l <"$OUT") control results of $RUN_ID -> $OUT ($(grep -c '"status":"applied"' "$OUT" || true) applied)"
