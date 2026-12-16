#!/usr/bin/env bash
# Local version of the CI job schema-compat: a throwaway Apicurio container (pinned in
# deploy/versions.env), the compatibility-check tests, then the schemas vs a base git ref.
# Usage: schema-check-local.sh <base-git-ref>
set -euo pipefail

BASE_REF="$1"
cd "$(dirname "$0")/../.."
IMAGE="$(sed -n 's/^APICURIO_IMAGE=//p' deploy/versions.env)"
TAG="$(sed -n 's/^APICURIO_IMAGE_TAG=//p' deploy/versions.env)"
NAME="apicurio-schema-check-$$"
docker run -d --rm --name "$NAME" -p 127.0.0.1::8080 "$IMAGE:$TAG" >/dev/null
trap 'docker rm -f "$NAME" >/dev/null 2>&1 || true' EXIT
URL="http://$(docker port "$NAME" 8080/tcp | head -n 1)"
for _ in $(seq 120); do curl -fs "$URL/apis/registry/v3/system/info" >/dev/null && break; sleep 1; done

APICURIO_IT_URL="$URL" uv run --locked pytest -q -m apicurio tests/integration
deploy/scripts/schema-compat.sh "$URL" "$BASE_REF"
