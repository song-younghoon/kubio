#!/usr/bin/env bash
# Precompile tests separately in both CARGO_TARGET_DIRs before this time box.
set -euo pipefail
cd "$(dirname "$0")/.."
work=${KUBIO_WORK:?source scripts/env.sh first}
for f in "$work"/{kubio-migrate,target-{default,lean}/release/kubio}; do test -x "$f"; done
if [[ $* == --dry-run ]]; then
    echo 'cap 30 s, setup 1 + warmup 0 + integration 18 + CLI 4 + cleanup 3 = 26 s'
    exit 0
fi
[[ $# == 0 ]]
for arm in default lean; do
    args=()
    if [[ $arm == lean ]]; then args+=(--no-default-features); fi
    export CARGO_TARGET_DIR="$work/target-$arm"
    cargo test --offline --workspace --locked "${args[@]}"
done
export KUBIO="$work/target-default/release/kubio"
testdir=$(mktemp -d "$work/l1.XXXXXXXX")
trap 'rm -rf -- "$testdir"' EXIT
cli="$work/kubio-migrate"
"$cli" inspect examples/m23/Caddyfile --format json > "$testdir/inspect.json"
"$cli" convert examples/m23/Caddyfile --out "$testdir/site.toml" \
    --report "$testdir/report.json" --kubio "$KUBIO" > /dev/null
"$KUBIO" check -c "$testdir/site.toml" > /dev/null
status=0
"$cli" convert examples/m23/Caddyfile.blocked --out "$testdir/no.toml" \
    --report "$testdir/block.json" --kubio "$KUBIO" > /dev/null || status=$?
[[ $status == 2 && ! -e $testdir/no.toml ]]
grep -q '"probe_deadline"' "$testdir/block.json"
echo 'CLI ready, check passed, P16 blocked'
python3 -B tests/docs.py
