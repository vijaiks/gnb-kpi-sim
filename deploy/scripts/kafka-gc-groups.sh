#!/usr/bin/env bash
# Delete empty Apicurio journal consumer groups (apicurio-registry-<uuid>, and the older random
# apicurio-<uuid>). Apicurio starts a new group on every start; the old ones stay behind, empty.
# Safe to re-run: Kafka refuses to delete a group that has active members.
# Usage: kafka-gc-groups.sh <kube-context> <namespace>
set -euo pipefail

CONTEXT="$1"
NS="$2"
kgroups() {
  kubectl --context "$CONTEXT" -n "$NS" exec ran-kafka-dual-role-0 -c kafka -- \
    bin/kafka-consumer-groups.sh --bootstrap-server localhost:9092 "$@"
}
UUID='[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}'
# --state prints a table: GROUP STATE
mapfile -t groups < <(kgroups --list --state Empty 2>/dev/null | awk 'NR > 1 {print $1}' |
  grep -E "^apicurio-(registry-)?${UUID}$" || true)
if [ "${#groups[@]}" -eq 0 ]; then
  echo "no empty apicurio consumer groups"
  exit 0
fi
args=()
for g in "${groups[@]}"; do args+=(--group "$g"); done
kgroups --delete "${args[@]}" >/dev/null 2>&1
echo "deleted ${#groups[@]} empty apicurio consumer group(s)"
