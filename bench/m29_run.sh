#!/usr/bin/env bash
# Usage: bash bench/m29_run.sh phase absolute-results-root [attempt-name]
set -euo pipefail
w=${KUBIO_WORK:?source scripts/env.sh}
phase=${1:?phase}
root=${2:?absolute result root}
label=${3:-$phase}
dir="$root/$label"
[[ $root == /* && -d $root && $label =~ ^[a-z0-9_-]+$ ]]
export KUBIO="$w/new/release/kubio" CADDY=/usr/bin/caddy
export PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$PWD/bench"
cli="$w/kubio-migrate"
if [[ $# -lt 4 ]]; then
    [[ ! -e $dir && -z $(find "$root" -name elapsed -empty -print -quit) ]]
    case "$phase" in
        walkthrough|life) cap=40 ;;
        boundary) cap=10 ;;
        manual) cap=15 ;;
        publication|variants) cap=30 ;;
        contracts) cap=50 ;;
        routes) cap=90 ;;
        reference|faults|scope|sessions|smoke|regression|native|http|negative|selection|serial|https|shared|guards|go)
            exec bash bench/m28_run.sh "$phase" "$root" "$label" ;;
        *) exit 64 ;;
    esac
    remaining=$(python3 -B -c 'import sys,pathlib
print(int(325-sum(float(p.read_text().splitlines()[-1]) for p in pathlib.Path(sys.argv[1]).rglob("elapsed"))))' "$root")
    (( remaining > 0 ))
    (( cap <= remaining )) || cap=$remaining
    mkdir "$dir"
    exec /usr/bin/time -f %e -o "$dir/elapsed" timeout --kill-after=2 "$cap" bash "$0" "$phase" "$root" "$label" inside
fi
case "$phase" in
    contracts|variants)
        box=$(mktemp -d "$w/m29.XXXXXXXX")
        trap 'rm -rf -- "$box"' EXIT
        cp -a --parents tests/{m22_sites.py,m22_sites_cases.py,m22_streams.py,tls.py,m23_contracts.py,m23_contract_variants.py,m24_contracts.py,m29_contracts.py} \
           examples/m22/{sites/Caddyfile.in,sites/public,streams/Caddyfile.in} "$box/"
        cd "$box"
        [[ -z $(find . -name '*.toml*' -print -quit) ]]
        unset PYTHONPATH
        args=(tests/m29_contracts.py)
        if [[ $phase == variants ]]; then args+=(--variants); fi ;;
    routes) args=(tests/m29_https.py) ;;
    life) args=(tests/m29_life.py) ;;
    boundary) args=(tests/m29_boundary.py) ;;
    manual) python3 -B bench/m29_steps.py "$dir" --dry-run; exec python3 -B bench/m29_steps.py "$dir" ;;
    walkthrough) args=(examples/m29/demo.py) ;;
    publication) args=(bench/m29_guards.py --old dist/m28/kubio) ;;
esac
if [[ $phase != boundary ]]; then args+=(--cli "$cli"); fi
cmd=(python3 -B "${args[@]}" --kubio "$KUBIO" --output "$dir/$phase.json")
"${cmd[@]}" --dry-run >/dev/null
"${cmd[@]}" >/dev/null
echo "$phase OK"
