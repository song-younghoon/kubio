#!/usr/bin/env bash
# Run one sealed phase in an unused directory. Count failed attempts too.
set -euo pipefail
w=${KUBIO_WORK:?source scripts/env.sh}
phase=${1:?phase}
root=${2:?absolute result root}
label=${3:-$phase}
[[ $root == /* && $label =~ ^[a-z0-9_-]+$ ]]
export KUBIO="$w/new/release/kubio" CADDY=/usr/bin/caddy PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$PWD/bench"
cli="$w/kubio-migrate"
dir="$root/$label"
old=${M27_KUBIO:-dist/m27/kubio}
if [[ $# -lt 4 ]]; then
    [[ -d $root && ! -e $dir ]]
    remaining=$(python3 -B -c 'import sys,pathlib
print(int(325-sum(float(p.read_text().splitlines()[-1]) for p in pathlib.Path(sys.argv[1]).rglob("elapsed"))))' "$root")
    (( remaining > 0 ))
    case "$phase" in
        smoke|regression|serial|http|negative|selection|https|shared|guards|native)
            exec bash bench/m27_run.sh "$phase" "$root" "$label" ;;
        reference|baseline|walkthrough|scope) cap=20 ;;
        sessions) cap=70 ;;
        faults|publication|variants|go) cap=30 ;;
        contracts) cap=50 ;;
        *) exit 64 ;;
    esac
    (( cap <= remaining )) || cap=$remaining
    mkdir "$dir"
    exec /usr/bin/time -f %e -o "$dir/elapsed" timeout --kill-after=2 "$cap" bash "$0" "$phase" "$root" "$label" inside
fi
name=$phase
case "$phase" in
    reference|baseline)
        bin="$KUBIO"
        if [[ $phase == baseline ]]; then bin=$old; fi
        name=reference; args=(tests/m28_reference.py --kubio "$bin") ;;
    contracts|variants)
        box=$(mktemp -d "$w/m28.XXXXXXXX")
        trap 'rm -rf -- "$box"' EXIT
        cp -a --parents tests/{m22_sites.py,m22_sites_cases.py,m22_streams.py,tls.py,m23_contracts.py,m23_contract_variants.py,m24_contracts.py,m28_contracts.py} \
           examples/m22/{sites/Caddyfile.in,sites/public,streams/Caddyfile.in} "$box/"
        cd "$box"
        [[ -z $(find . -name '*.toml*' -print -quit) ]]
        unset PYTHONPATH
        args=(tests/m28_contracts.py --cli "$cli" --kubio "$KUBIO")
        if [[ $phase == variants ]]; then args+=(--variants); fi ;;
    sessions) name=auth; args=(tests/m28_https.py --cli "$cli" --kubio "$KUBIO") ;;
    scope) args=(tests/m28_scope.py) ;;
    faults) args=(tests/m28_faults.py) ;;
    publication) name=guards; args=(bench/m28_guards.py --cli "$cli" --old "$old" --kubio "$KUBIO") ;;
    walkthrough) args=(examples/m28/demo.py exercise --cli "$cli" --kubio "$KUBIO") ;;
    go)
        printf '{"setup":1,"tests":23,"cleanup":1,"cap_s":30}\n' >"$dir/plan.json"
        "$w/load.test" -test.timeout 22s -test.v >"$dir/go.log"
        "$w/m10.test" -test.timeout 5s -test.v >>"$dir/go.log"
        "$w/m22load.test" -test.timeout 12s -test.v >>"$dir/go.log"
        exit ;;
esac
cmd=(python3 -B "${args[@]}" --output "$dir/$name.json")
"${cmd[@]}" --dry-run >/dev/null
"${cmd[@]}" >/dev/null
echo "$phase OK"
