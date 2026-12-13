#!/usr/bin/env bash
# Re-ingest ran.pm.v1 messages that landed in pm_kafka_errors (the dead-letter table) with a
# server-class error and remove them from it. With kafka_handle_error_mode = 'stream', any
# exception while reading a block, including a transient one such as MEMORY_LIMIT_EXCEEDED,
# sends the block's messages here and commits their offsets, so this is how such rows reach
# pm_1m. Parse errors (bad data; error_class from migration 010) are not replayed and stay
# listed. Safe to re-run: pm_1m is a ReplacingMergeTree, and a message that fails again is
# logged again with a new received_at, so this run does not delete it.
# Usage: replay-errors.sh <kube-context> <namespace>
set -euo pipefail

CONTEXT="$1"
NS="$2"
ch() {
  # shellcheck disable=SC2016  # $CLICKHOUSE_* must expand inside the pod, not locally
  kubectl --context "$CONTEXT" -n "$NS" exec -i clickhouse-0 -- \
    sh -c 'exec clickhouse-client --user "$CLICKHOUSE_USER" --password "$CLICKHOUSE_PASSWORD" "$@"' _ "$@"
}
# A literal cutoff (not a temporary table): DELETE runs as a mutation outside this session.
CUTOFF="$(ch -q "SELECT toString(now64(3))")"
ch -n --param_cutoff="$CUTOFF" <<'SQL'
SELECT count() AS to_replay FROM default.pm_kafka_errors
WHERE kafka_topic = 'ran.pm.v1' AND error_class = 'server' AND received_at < {cutoff:DateTime64(3)};
INSERT INTO default.pm_ingest (raw, kafka_topic, kafka_partition, kafka_offset)
SELECT raw, kafka_topic, kafka_partition, kafka_offset FROM default.pm_kafka_errors
WHERE kafka_topic = 'ran.pm.v1' AND error_class = 'server' AND received_at < {cutoff:DateTime64(3)};
DELETE FROM default.pm_kafka_errors
WHERE kafka_topic = 'ran.pm.v1' AND error_class = 'server' AND received_at < {cutoff:DateTime64(3)};
SELECT count() AS errors_left FROM default.pm_kafka_errors;
SQL
