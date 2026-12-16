#!/usr/bin/env bash
# bash bench/m30_run.sh PHASE ABSOLUTE_OUTPUT_ROOT [NEW_ATTEMPT_LABEL]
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
        baseline) cap=15 ;;
        manual) cap=15 ;;
        passive) cap=28 ;;
        distribution) cap=55 ;;
        transport) cap=70 ;;
        publication|variants) cap=30 ;;
        contracts) cap=50 ;;
        reference|faults|scope|sessions|smoke|regression|native|http|negative|selection|serial|https|shared|guards|go|walkthrough|boundary|routes)
            exec bash bench/m29_run.sh "$phase" "$root" "$label" ;;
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
        box=$(mktemp -d "$w/m30.XXXXXXXX")
        trap 'rm -rf -- "$box"' EXIT
        cp -a --parents tests/{m22_sites.py,m22_sites_cases.py,m22_streams.py,tls.py,m23_contracts.py,m23_contract_variants.py,m24_contracts.py,m30_contracts.py} \
           examples/m22/{sites/Caddyfile.in,sites/public,streams/Caddyfile.in} "$box/"
        cd "$box"
        [[ -z $(find . -name '*.toml*' -print -quit) ]]
        unset PYTHONPATH
        args=(tests/m30_contracts.py)
        if [[ $phase == variants ]]; then args+=(--variants); fi ;;
    baseline) args=(examples/m30/baseline.py)
        KUBIO="$PWD/dist/m29/kubio"; cli="$PWD/dist/m29/kubio-migrate" ;;
    distribution) args=(examples/m30/demo.py) ;;
    transport) args=(tests/m30_faults.py) ;;
    manual) python3 -B bench/m30_steps.py "$dir" --dry-run; exec python3 -B bench/m30_steps.py "$dir" ;;
    passive) args=(tests/m30_passive.py) ;;
    publication) args=(bench/m30_guards.py) ;;
esac
[[ $phase == baseline ]] || args+=(--cli "$cli")
cmd=(python3 -B "${args[@]}" --kubio "$KUBIO" --output "$dir/$phase.json")
"${cmd[@]}" --dry-run >/dev/null
"${cmd[@]}" >/dev/null
echo "$phase OK"
