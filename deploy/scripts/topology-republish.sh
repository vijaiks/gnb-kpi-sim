#!/usr/bin/env bash
# Publish a run's topology again (current schema, e.g. with timezone) from the simulator pod.
# The run's config_hash comes from sim_runs; the tool refuses if the pod's config differs.
# Usage: topology-republish.sh <kube-context> <clickhouse-namespace> <sim-namespace> <run-id>
set -euo pipefail

CONTEXT="$1"
CH_NS="$2"
SIM_NS="$3"
RUN_ID="$4"
if ! [[ "$RUN_ID" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$ ]]; then
  echo "invalid run id: $RUN_ID" >&2
  exit 2
fi

# shellcheck disable=SC2016  # $CLICKHOUSE_* must expand inside the pod, not locally
hash=$(kubectl --context "$CONTEXT" -n "$CH_NS" exec -i clickhouse-0 -- \
  sh -c 'exec clickhouse-client --user "$CLICKHOUSE_USER" --password "$CLICKHOUSE_PASSWORD" "$@"' _ \
  --param_run="$RUN_ID" --format TSV \
  --query "SELECT any(config_hash) FROM default.sim_runs FINAL WHERE run_id = {run:String}")
if ! [[ "$hash" =~ ^[0-9a-f]{64}$ ]]; then
  echo "run $RUN_ID: no config_hash in sim_runs" >&2
  exit 1
fi
kubectl --context "$CONTEXT" -n "$SIM_NS" exec deploy/sim -- \
  python -m sim.tools.republish_topology --run-id "$RUN_ID" --config-hash "$hash"
