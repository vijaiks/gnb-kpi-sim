#!/usr/bin/env bash
# Check the record schemas against a base git ref under the compatibility rule of
# schemas/registry.json (BACKWARD), using a throwaway Apicurio Registry 3.x.
# Exit: 0 compatible (or no baseline at the base ref), 1 incompatible, 2 error.
# Usage: schema-compat.sh <registry-url> <base-git-ref> [new-schemas-dir (default: schemas)]
set -euo pipefail

URL="$1"
BASE_REF="$2"
NEW="${3:-schemas}"
cd "$(dirname "$0")/../.."

if ! git cat-file -e "$BASE_REF^{commit}" 2>/dev/null; then
  echo "base ref $BASE_REF not found: nothing to compare"
  exit 0
fi
if ! git cat-file -e "$BASE_REF:schemas/registry.json" 2>/dev/null; then
  echo "base $BASE_REF has no schemas/registry.json (before the v0.1.0 baseline): nothing to compare"
  exit 0
fi

BASE="$(mktemp -d)"
trap 'rm -rf "$BASE"' EXIT
files="$(uv run --locked python -c 'import json, sys
m = json.load(open(sys.argv[1]))
print("\n".join(a["file"] for a in m["artifacts"].values()))' "$NEW/registry.json")"
for f in $files; do
  git show "$BASE_REF:schemas/$f" > "$BASE/$f" 2>/dev/null || rm -f "$BASE/$f"  # new schema: no base
done
echo "schemas in $NEW vs $BASE_REF:"
uv run --locked python -m sim.tools.schema_registry check \
  --url "$URL" --base "$BASE" --new "$NEW" --manifest "$NEW/registry.json"
