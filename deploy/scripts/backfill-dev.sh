#!/usr/bin/env bash
# Run the backfill as a Kubernetes Job in the sim namespace and wait for it.
# Replaces any previous sim-backfill Job. Exits non-zero if the Job fails or times out.
# Usage: backfill-dev.sh <kube-context> <sim-namespace> <days> <run-id> <validate> <image-repo> <image-tag> [output]
set -euo pipefail

CONTEXT="$1"
NS="$2"
DAYS="$3"
RUN_ID="$4"
VALIDATE="$5"
IMAGE_REPO="$6"
IMAGE_TAG="$7"
OUTPUT="${8:-kafka}"
K=(kubectl --context "$CONTEXT" -n "$NS")
JOB=sim-backfill

"${K[@]}" delete job "$JOB" --ignore-not-found --wait >/dev/null

helm template sim deploy/helm/sim --namespace "$NS" \
  --set image.repository="$IMAGE_REPO" --set image.tag="$IMAGE_TAG" \
  --set backfill.enabled=true --set service.enabled=false --set backfill.output="$OUTPUT" \
  --set backfill.days="$DAYS" --set backfill.runId="$RUN_ID" --set validate="$VALIDATE" |
  "${K[@]}" apply -f -

start=$(date +%s)
echo "waiting for job/$JOB (days=$DAYS run-id=$RUN_ID validate=$VALIDATE output=$OUTPUT) ..."
while true; do
  complete=$("${K[@]}" get job "$JOB" -o jsonpath='{.status.conditions[?(@.type=="Complete")].status}')
  failed=$("${K[@]}" get job "$JOB" -o jsonpath='{.status.conditions[?(@.type=="Failed")].status}')
  if [ "$complete" = "True" ] || [ "$failed" = "True" ]; then
    break
  fi
  sleep 5
done
elapsed=$(($(date +%s) - start))

echo "---- job logs (tail) ----"
"${K[@]}" logs "job/$JOB" --tail=12 || true
echo "-------------------------"
if [ "$failed" = "True" ]; then
  echo "job/$JOB FAILED after ${elapsed}s" >&2
  exit 1
fi
echo "job/$JOB completed in ${elapsed}s ($((elapsed / 60))m $((elapsed % 60))s)"
