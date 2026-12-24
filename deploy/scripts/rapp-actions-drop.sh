#!/usr/bin/env bash
# Delete one rApp's records of one run from rapp_actions, so the rApp can be replayed on the
# run with new settings or a new version. Action ids are deterministic and rapp_actions keeps
# the first record per id, so without this a replay with the same episodes keeps the old
# alerts. Other rApps, other runs and the run's PM, labels and topology are untouched.
# Refuses while records may still arrive (deploy/scripts/wait-ingested.sh: run finished, lag 0).
# Usage: rapp-actions-drop.sh <kube-context> <namespace> <run-id> <rapp-id> [timeout-seconds]
set -euo pipefail

CONTEXT="$1"
NS="$2"
RUN_ID="$3"
RAPP_ID="$4"
TIMEOUT="${5:-120}"
for v in "$RUN_ID" "$RAPP_ID"; do
  if ! [[ "$v" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$ ]]; then
    echo "invalid id: $v" >&2
    exit 1
  fi
done

if ! "$(dirname "$0")/wait-ingested.sh" "$CONTEXT" "$NS" "$RUN_ID" "$TIMEOUT"; then
  echo "refused: not deleting $RAPP_ID actions of run $RUN_ID" >&2
  exit 1
fi

# shellcheck disable=SC2016  # $CLICKHOUSE_* must expand inside the pod, not locally
kubectl --context "$CONTEXT" -n "$NS" exec -i clickhouse-0 -- \
  sh -c 'exec clickhouse-client --user "$CLICKHOUSE_USER" --password "$CLICKHOUSE_PASSWORD" "$@"' _ \
  --param_run="$RUN_ID" --param_rapp="$RAPP_ID" <<'SQL'
DELETE FROM default.rapp_actions WHERE run_id = {run:String} AND rapp_id = {rapp:String};
SQL
echo "deleted the $RAPP_ID records of run $RUN_ID from rapp_actions"
