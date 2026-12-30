#!/usr/bin/env bash
# A walk through siblint on a small repository and on one real upstream fix.
# Offline; needs git and an installed siblint.  Run from anywhere:
#
#     examples/demo.sh
#
set -euo pipefail

if ! command -v siblint > /dev/null; then
    echo "examples/demo.sh: siblint is not installed in this environment." >&2
    echo "From the repository root: python3 -m venv .venv && . .venv/bin/activate && pip install -e ." >&2
    exit 2
fi

here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

say() { printf '\n== %s ==\n\n' "$*"; }

# siblint exits with 1 when it reports candidates; show the status instead of stopping.
run() {
    printf '$ %s\n' "$*"
    local status=0
    "$@" || status=$?
    printf '(exit status %d)\n' "$status"
}

say "1. A repository and an incomplete fix"
cp -r "$here/shop" "$work/shop"
cd "$work/shop"
git init -q .
git add -A
git -c user.name=demo -c user.email=demo@example.invalid commit -q -m "baseline"
git apply "$here/incomplete-fix.patch"
echo "The fix rounds the tax the way the ledger does and adds a REFUNDED status:"
echo
git --no-pager diff --unified=0 | grep -E '^[-+][^-+]' || true

say "2. Which sibling sites did the diff not touch?"
run siblint check --no-patches

say "3. Why was the first pattern candidate reported, and what would the fix look like?"
siblint check --format json --output "$work/report.json" || true
first=$(python3 -c '
import json, sys
candidates = json.load(open(sys.argv[1]))["candidates"]
print(next(c["id"] for c in candidates if c["patch"]))' "$work/report.json")
run siblint explain "$first"

say "4. Apply the transplanted edit there and check again"
run siblint apply "$first"
git --no-pager diff --stat
run siblint check --no-patches --min-confidence 0.65

say "5. A real case: a Vue fix that needed a second commit"
vue="$work/vue"
run siblint bench case B-vuecore-862edfd91a-287bd99994-1 --to "$vue" --fixtures "$here/../bench/fixtures"
echo
echo "seed.patch is the first commit (862edfd91a2c).  The site listed above is the one"
echo "that upstream fixed two days later in a second commit (287bd999942e)."
echo
run siblint check --repo "$vue" --patch "$vue/seed.patch"
