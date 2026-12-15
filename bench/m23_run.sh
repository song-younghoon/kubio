#!/usr/bin/env bash
# Each run starts with a fresh evidence directory. Use an absolute path to Kubio X.
set -euo pipefail
cd "$(dirname "$0")/.."
work=${KUBIO_WORK:?source scripts/env.sh first}
r=${1:?new output directory}
cli="$work/kubio-migrate"
x=${2:?M22.5 Kubio X}
[[ $r == /* && $x == /* && -x $cli && -x $x && $# == 2 ]]
mkdir "$r"
box=$(mktemp -d "$work/pair.XXXXXXXX")
trap 'rm -rf -- "$box"' EXIT
cp -a --parents tests/{m22_sites.py,m22_sites_cases.py,m22_streams.py,tls.py,m23_contracts.py,m23_contract_variants.py} \
    examples/m22/{sites/Caddyfile.in,sites/public,streams/Caddyfile.in} \
    bench/results/m22_5/checks-summary.json "$box/"
[[ -z $(find "$box" -name '*.toml*' -print -quit) ]]

measure_m23() {
    local key=$1
    shift
    local cmd=(python3 -B "$@" --cli "$cli" --kubio "$x" --output "$r/$key.json")
    /usr/bin/time -f %e -o "$r/$key.dry.time" "${cmd[@]}" --dry-run
    /usr/bin/time -f %e -o "$r/$key.time" "${cmd[@]}"
}
(
    cd "$box"
    measure_m23 contracts tests/m23_contracts.py
    measure_m23 variants tests/m23_contracts.py --variants
)
measure_m23 negative bench/m23_negative.py
/usr/bin/time -f %e -o "$r/smoke.dry.time" bench/m23_smoke.sh --dry-run > "$r/smoke.plan"
# Keep command output private until the successful test summaries are extracted.
/usr/bin/time -f %e -o "$r/smoke.time" timeout -k 1 27 bench/m23_smoke.sh >"$box/tests.log" 2>&1
grep -E '^(test result:|CLI ready|Documented examples)' "$box/tests.log" > "$r/smoke.log"
