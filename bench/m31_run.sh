#!/usr/bin/env bash
# PHASE absolute-empty-or-partial-root [new-attempt-name]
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
        preflight) cap=15 ;;
        admin) cap=8 ;;
        windows) cap=58 ;;
        demo) cap=35 ;;
        life) cap=32 ;;
        publication|variants) cap=30 ;;
        contracts) cap=50 ;;
        reference|smoke|regression|native|go|faults|scope|boundary|distribution|serial|http|routes|walkthrough|sessions|https|shared|guards|negative|selection|transport|passive)
            exec bash bench/m30_run.sh "$phase" "$root" "$label" ;;
        *) exit 64 ;;
    esac
    remaining=$(python3 -B -c 'import sys,pathlib
print(int(325-sum(float(p.read_text().splitlines()[-1]) for p in pathlib.Path(sys.argv[1]).rglob("elapsed"))))' "$root")
    ((remaining > 0))
    ((cap <= remaining)) || cap=$remaining
    mkdir "$dir"
    exec /usr/bin/time -f %e -o "$dir/elapsed" timeout --kill-after=2 "$cap" bash "$0" "$phase" "$root" "$label" inside
fi
case "$phase" in
    contracts|variants)
        box=$(mktemp -d "$w/m31.XXXXXXXX")
        trap 'rm -r -- "$box"' EXIT
        cp -a --parents tests/{m22_sites.py,m22_sites_cases.py,m22_streams.py,tls.py,m23_contracts.py,m23_contract_variants.py,m24_contracts.py,m31_contracts.py} \
           examples/m22/{sites/Caddyfile.in,sites/public,streams/Caddyfile.in} "$box/"
        cd "$box"
        [[ -z $(find . -name '*.toml*' -print -quit) ]]
        unset PYTHONPATH
        args=(tests/m31_contracts.py)
        if [[ $phase == variants ]]; then args+=(--variants); fi ;;
    preflight) args=(bench/m31_reference.py) ;;
    admin) args=(tests/m31_admin.py --kubio "$KUBIO") ;;
    windows) args=(examples/m31/demo.py) ;;
    demo)
        (cd dist/m31; sha256sum --quiet -c SHA256SUMS; cp SHA256SUMS "$dir")
        cmd=(python3 -B examples/m31/demo.py --kubio "$PWD/dist/m31/kubio" --cli "$PWD/dist/m31/kubio-migrate")
        "${cmd[@]}" --dry-run
        "${cmd[@]}" >"$dir/steps.txt"
        exit ;;
    life) args=(tests/m31_life.py) ;;
    publication) args=(bench/m31_guards.py) ;;
esac
[[ $phase == preflight || $phase == admin ]] || args+=(--cli "$cli" --kubio "$KUBIO")
cmd=(python3 -B "${args[@]}" --output "$dir/$phase.json")
"${cmd[@]}" --dry-run >/dev/null
"${cmd[@]}" >/dev/null
echo "$phase OK"
