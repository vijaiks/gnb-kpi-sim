#!/usr/bin/env bash
# Run an rApp replay as a Kubernetes Job and wait for it. Replaces any previous Job of that rApp.
# Exits non-zero if the Job fails or times out.
# Usage: rapp-job.sh <kube-context> <namespace> <rapp: sleeping-cell|energy-saving> <run-id> <output> <image-repo> <image-tag>
set -euo pipefail

CONTEXT="$1"
NS="$2"
RAPP="$3"
RUN_ID="$4"
OUTPUT="$5"
IMAGE_REPO="$6"
IMAGE_TAG="$7"
K=(kubectl --context "$CONTEXT" -n "$NS")

case "$RAPP" in
  sleeping-cell) KEY=sleepingCell ;;
  energy-saving) KEY=energySaving ;;
  *) echo "unknown rApp: $RAPP" >&2; exit 2 ;;
esac
JOB="rapp-$RAPP"

"${K[@]}" delete job "$JOB" --ignore-not-found --wait >/dev/null

helm template rapps deploy/helm/rapps --namespace "$NS" \
  --set image.repository="$IMAGE_REPO" --set image.tag="$IMAGE_TAG" \
  --set "$KEY.enabled=true" --set "$KEY.runId=$RUN_ID" --set "$KEY.output=$OUTPUT" |
  "${K[@]}" apply -f -

start=$(date +%s)
echo "waiting for job/$JOB (run-id=$RUN_ID output=$OUTPUT) ..."
while true; do
  complete=$("${K[@]}" get job "$JOB" -o jsonpath='{.status.conditions[?(@.type=="Complete")].status}')
  failed=$("${K[@]}" get job "$JOB" -o jsonpath='{.status.conditions[?(@.type=="Failed")].status}')
  if [ "$complete" = "True" ] || [ "$failed" = "True" ]; then
    break
  fi
  sleep 10
done
elapsed=$(($(date +%s) - start))

echo "---- job logs (tail) ----"
"${K[@]}" logs "job/$JOB" --tail=8 || true
echo "-------------------------"
if [ "$failed" = "True" ]; then
  echo "job/$JOB FAILED after ${elapsed}s" >&2
  exit 1
fi
echo "job/$JOB completed in ${elapsed}s ($((elapsed / 60))m $((elapsed % 60))s)"
